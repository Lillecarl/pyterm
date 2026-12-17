"""Lanes as gRPC calls over HTTP/3, for load balancers that speak HTTP/3.

The HTTP/3 twin of `tether.mux`: each lane is a gRPC call on a request
stream, with the same headers, trailers and spares. Only the dialer opens
calls, as only an HTTP/3 client may. The listener opens a lane by answering
one of the dialer's spare calls to `mux.SPARE_PATH` with the label in
`mux.LABEL_HEADER`.

A balancer routes each call on its own, so a carrier that crosses one runs
inside a single call: `tunnel.inside` over a lane of this carrier.
`tether.quic` drives the connection.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import unquote

import anyio
import anyio.lowlevel
from aioquic.h3.connection import ErrorCode
from aioquic.h3.events import DataReceived, GoAwayReceived, H3Event, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import HandshakeCompleted, QuicEvent

from tether import mux, quic, tunnel
from tether.mux import (
    FINISHED,
    LABEL_HEADER,
    OPENED,
    SPARE_MIN_LIFE,
    SPARE_PATH,
    Headers,
    decode_label,
    encode_label,
    request,
)
from tether.quic import QuicLane
from tether.signal import Signal


@dataclass(frozen=True, slots=True)
class Settings(quic.Settings):
    spares: int = 4
    """Calls the dialer keeps open for the listener to open lanes on. The listener's `open` waits for one."""
    spare_timeout: float = 10.0
    """Seconds the listener's `open` waits for a spare. A proxy can stop the spares for good, and nothing else says so."""


class Calls(quic.Connection):
    """The lanes of one HTTP/3 connection, each a gRPC call. Dial one with `dialing`; a `CallServer` accepts them."""

    SETTINGS: ClassVar[type[quic.Settings]] = Settings
    CANCEL: ClassVar[int] = ErrorCode.H3_REQUEST_CANCELLED
    settings: Settings

    def __init__(
        self, quic_connection: QuicConnection, send: quic.Send, settings: Settings, server: CallServer | None = None
    ) -> None:
        super().__init__(quic_connection, send, settings, server)
        self._authority = b"tether"
        self._extra: Headers = ()
        self._parked: dict[int, float] = {}
        """The dialer's spare calls that the listener has not answered, with when each was opened."""
        self._parking = self._client
        """The dialer offers spares. Off once the peer answers one without a label, or resets one at once."""
        self._spares: deque[int] = deque()
        """The listener's spare calls, oldest first."""
        self._spare = Signal()

    async def open(self, label: str) -> QuicLane:
        await anyio.lowlevel.checkpoint()
        self._check()
        if not self._client:
            return await self._claim(label)
        ident = self._quic.get_next_available_stream_id()
        self._h3.send_headers(ident, request(b"/" + encode_label(label), b"https", self._authority, self._extra))
        lane = self._lanes[ident] = QuicLane(self, ident, label)
        self._wake()
        return lane

    async def _claim(self, label: str) -> QuicLane:
        with anyio.move_on_after(self.settings.spare_timeout):
            while True:
                self._check()
                if self._spares:
                    break
                await self._spare.wait()
        if not self._spares:
            raise anyio.BrokenResourceError(f"no spare call came from the dialer in {self.settings.spare_timeout:g} s")
        ident = self._spares.popleft()
        self._h3.send_headers(ident, [*OPENED, (LABEL_HEADER, encode_label(label))])
        lane = self._lanes[ident] = QuicLane(self, ident, label)
        self._wake()
        return lane

    def _park(self) -> None:
        while self._parking and self._failure is None and len(self._parked) < self.settings.spares:
            ident = self._quic.get_next_available_stream_id()
            self._h3.send_headers(ident, request(SPARE_PATH, b"https", self._authority, self._extra))
            self._parked[ident] = time.monotonic()
            self._wake()

    def _send_chunk(self, lane: QuicLane, chunk: bytes) -> None:
        self._h3.send_data(lane.ident, chunk, end_stream=False)

    def _send_end(self, lane: QuicLane) -> None:
        if self._client:
            self._h3.send_data(lane.ident, b"", end_stream=True)
        else:
            self._h3.send_headers(lane.ident, FINISHED, end_stream=True)

    def _end_stream(self, ident: int, code: int) -> None:
        self._h3.terminate_request(ident, error_code=code)
        self._wake()

    def _forget(self, lane: QuicLane) -> None:
        super()._forget(lane)
        self._park()

    # The connection.

    async def _start(self, authority: str, headers: Headers) -> None:
        self._authority = authority.encode()
        self._extra = tuple(headers)
        self._park()
        await self._opened.wait()
        self._check()

    def _quic_event(self, event: QuicEvent) -> None:
        super()._quic_event(event)
        if isinstance(event, HandshakeCompleted):
            if self._server is not None and not self._server._arrived(self):
                self._quic.close(error_code=ErrorCode.H3_EXCESSIVE_LOAD, reason_phrase="no room")
                self._fail(anyio.BrokenResourceError("the server had no room"))
                return
            self._opened.set()

    def _http_event(self, event: H3Event) -> None:
        match event:
            case HeadersReceived(stream_id=ident, headers=headers, stream_ended=ended, is_trailers=trailers):
                fields = dict(headers)
                if not self._client and not trailers:
                    self._requested(ident, fields)
                elif ident in self._parked and not trailers:
                    self._answered(ident, fields)
                else:
                    self._status(ident, fields)
                if ended:
                    self._ended(ident)
            case DataReceived(stream_id=ident, data=data, stream_ended=ended):
                if (lane := self._lanes.get(ident)) is not None:
                    if data:
                        lane._arrived(data)
                elif data:
                    # Nothing reads a call that is no lane, so its credit goes back at once.
                    self._quic.consume_stream_data(ident, len(data))
                if ended:
                    self._ended(ident)
            case GoAwayReceived():
                # As the HTTP/2 mux does: the carrier ends, and the session above redials.
                self._quic.close(error_code=ErrorCode.H3_NO_ERROR)
                self._fail(anyio.BrokenResourceError("the peer is going away"))
            case _:
                pass

    def _ended(self, ident: int) -> None:
        if (lane := self._lanes.get(ident)) is not None:
            lane._ended()
            if lane._eof_sent:
                self._forget(lane)

    def _requested(self, ident: int, headers: dict[bytes, bytes]) -> None:
        path = headers.get(b":path", b"/")
        if path == SPARE_PATH:
            self._spares.append(ident)
            self._spare.fire()
            return
        if self._arrived(QuicLane(self, ident, decode_label(path.removeprefix(b"/")))):
            self._h3.send_headers(ident, OPENED)

    def _answered(self, ident: int, headers: dict[bytes, bytes]) -> None:
        """The listener answered a spare call: with a label it opened a lane; without one it knows no spares."""
        del self._parked[ident]
        label = headers.get(LABEL_HEADER)
        if label is None or headers.get(b":status") != b"200":
            self._parking = False
            self._end_stream(ident, self.CANCEL)
            return
        self._arrived(QuicLane(self, ident, decode_label(label)))
        self._park()

    def _status(self, ident: int, headers: dict[bytes, bytes]) -> None:
        """Break a call that failed: a gRPC status other than 0, or an HTTP one other than 200 from a proxy."""
        if (lane := self._lanes.get(ident)) is None:
            return
        if (http := headers.get(b":status", b"200")) != b"200":
            self._forget(lane)
            self._end_stream(ident, self.CANCEL)
            lane._break(anyio.BrokenResourceError(f"HTTP status {http.decode()}"), discard=True)
            return
        status = headers.get(b"grpc-status")
        if status is None or status == b"0":
            return
        message = unquote(headers.get(b"grpc-message", b"").decode("ascii", errors="replace"))
        lane._break(anyio.BrokenResourceError(f"grpc-status {status.decode()}: {message}"), discard=False)

    def _arrived(self, lane: QuicLane) -> bool:
        """Queue a lane the peer opened for `accept`, or refuse it for want of room."""
        try:
            self._accept_send.send_nowait(lane)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self.refused += 1
            self._end_stream(lane.ident, ErrorCode.H3_REQUEST_REJECTED)
            return False
        self._lanes[lane.ident] = lane
        return True

    def _reset(self, ident: int, code: int) -> None:
        # A rejected spare came before the peer's stream limit did: `_park` heeds it on the next room.
        if (parked := self._parked.pop(ident, None)) is not None and code != ErrorCode.H3_REQUEST_REJECTED:
            self._lost_spare(parked)
        if ident in self._spares:
            self._spares.remove(ident)
        super()._reset(ident, code)

    def _lost_spare(self, parked: float) -> None:
        """Replace a spare that something reset, such as a proxy's idle timeout. One reset at once is a refusal."""
        if time.monotonic() - parked < SPARE_MIN_LIFE:
            self._parking = False
        self._park()

    def _fail(self, failure: BaseException) -> None:
        if self._failure is not None:
            return
        super()._fail(failure)
        self._parked.clear()
        self._spares.clear()
        self._spare.fire()


def dialing(
    host: str,
    port: int,
    configuration: QuicConfiguration,
    settings: Settings | None = None,
    authority: str | None = None,
    headers: Headers = (),
) -> AbstractAsyncContextManager[Calls]:
    """Lanes as gRPC calls to *host*, for the life of the block. See `quic.dialing`."""
    return quic.dialing(Calls, host, port, configuration, settings, authority, headers)


@asynccontextmanager
async def tunneling(
    host: str,
    port: int,
    configuration: QuicConfiguration,
    settings: mux.Settings | None = None,
    authority: str | None = None,
    headers: Headers = (),
) -> AsyncIterator[mux.Mux]:
    """A carrier in one tunnel call over HTTP/3 to *host*, for the life of the block: the way through a balancer.

    The connection offers no spares: a `tunnel.TunnelServer` behind the balancer answers none.
    """
    outer = Settings(spares=0)
    async with (
        dialing(host, port, configuration, outer, authority, headers) as calls,
        tunnel.inside(await calls.open(tunnel.TUNNEL), settings) as inner,
    ):
        yield inner


class CallServer(quic.Server[Calls]):
    """Each HTTP/3 connection a client opens on one UDP socket is a carrier."""

    connection: ClassVar[type[quic.Connection]] = Calls
