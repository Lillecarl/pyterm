"""Lanes as WebTransport streams, over HTTP/3 on QUIC.

The dialer opens a WebTransport session with an extended CONNECT to `PATH`
(`:protocol webtransport`), and the listener answers 200. Each lane is a
bidirectional stream of that session, and either side opens one. A stream
has no name, so its first bytes are a `Greeting`: msgspec in one gRPC
Length-Prefixed-Message, as `pywire.sockets` greets.

`pywire.quic` drives the connection. A browser's `WebTransport` reaches a
`TransportServer` the same way.
"""

from __future__ import annotations

import dataclasses
import math
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import ClassVar, Final

import anyio
import anyio.lowlevel
import msgspec
from aioquic.h3.events import DataReceived, H3Event, HeadersReceived, WebTransportStreamDataReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import QuicEvent, StreamDataReceived

from pywire import quic
from pywire.framing import PREFIX, UNCOMPRESSED, frame
from pywire.mux import Headers
from pywire.quic import QuicLane

PATH: Final = b"/pywire.Mux/Transport"

CANCELLED: Final = 0x52E4A40FA8DB
"""WebTransport's application error 0, as HTTP/3 carries it on a stream (draft-ietf-webtrans-http3)."""

MAX_DATAGRAM_FRAME: Final = 65536
"""WebTransport needs QUIC datagrams on, though no lane sends one."""


class Greeting(msgspec.Struct, frozen=True, tag="greeting"):
    label: str


_greeting = msgspec.msgpack.Decoder(Greeting)


@dataclass(frozen=True, slots=True)
class Settings(quic.Settings):
    greeting_limit: int = 4096
    """Bytes a lane's greeting may take."""
    greeting_timeout: float = 10.0
    """Seconds a lane's greeting may take. A stream past it is refused, so silent streams hold no stream slots."""


@dataclass(slots=True)
class _Greeting:
    """The first bytes of a stream the peer opened, until its greeting is whole."""

    deadline: float
    data: bytearray = dataclasses.field(default_factory=bytearray)
    begun: bool = False
    """HTTP/3 has parsed the stream's header. Until then only QUIC knows of it."""


class Transport(quic.Connection):
    """The lanes of one WebTransport session. Dial one with `dialing`; a `TransportServer` accepts them."""

    SETTINGS: ClassVar[type[quic.Settings]] = Settings
    CANCEL: ClassVar[int] = CANCELLED
    WEBTRANSPORT: ClassVar[bool] = True
    settings: Settings

    def __init__(
        self,
        quic_connection: QuicConnection,
        send: quic.Send,
        settings: Settings,
        server: TransportServer | None = None,
    ) -> None:
        super().__init__(quic_connection, send, settings, server)
        self._session: int | None = None
        self._greetings: dict[int, _Greeting] = {}
        """In arrival order, so the first holds the earliest deadline."""
        self._newest: dict[int, int] = {}
        """The peer's newest stream of each kind (`ident & 3`). One above it is new; one below it, only if unseen."""
        self._unseen: set[int] = set()
        """The peer's streams below the newest that QUIC has not delivered yet: they arrive out of order."""

    @classmethod
    def configured(
        cls, configuration: QuicConfiguration, settings: quic.Settings, *, is_client: bool
    ) -> QuicConfiguration:
        return dataclasses.replace(
            super().configured(configuration, settings, is_client=is_client),
            max_datagram_frame_size=MAX_DATAGRAM_FRAME,
        )

    async def open(self, label: str) -> QuicLane:
        await anyio.lowlevel.checkpoint()
        self._check()
        if self._session is None:
            raise RuntimeError("the session is not open")
        ident = self._h3.create_webtransport_stream(self._session)
        self._quic.send_stream_data(ident, frame(msgspec.msgpack.encode(Greeting(label))))
        lane = self._lanes[ident] = QuicLane(self, ident, label)
        self._wake()
        return lane

    def _send_chunk(self, lane: QuicLane, chunk: bytes) -> None:
        self._quic.send_stream_data(lane.ident, chunk)

    def _send_end(self, lane: QuicLane) -> None:
        self._quic.send_stream_data(lane.ident, b"", end_stream=True)

    # The session.

    async def _start(self, authority: str, headers: Headers) -> None:
        self._session = self._quic.get_next_available_stream_id()
        self._h3.send_headers(
            self._session,
            [
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":scheme", b"https"),
                (b":authority", authority.encode()),
                (b":path", PATH),
                *headers,
            ],
        )
        self._wake()
        await self._opened.wait()
        self._check()

    def _headers(self, ident: int, headers: dict[bytes, bytes]) -> None:
        if self._client:
            if ident != self._session:
                return
            if (status := headers.get(b":status")) == b"200":
                self._opened.set()
            else:
                self._fail(anyio.BrokenResourceError("HTTP status %s" % ((status or b"none").decode(),)))
            return
        wanted = (
            headers.get(b":method") == b"CONNECT"
            and headers.get(b":protocol") == b"webtransport"
            and headers.get(b":path") == PATH
        )
        if not wanted or self._session is not None:
            self._h3.send_headers(ident, [(b":status", b"404")], end_stream=True)
            return
        if self._server is not None and not self._server._arrived(self):
            self._h3.send_headers(ident, [(b":status", b"503")], end_stream=True)
            return
        self._session = ident
        self._h3.send_headers(ident, [(b":status", b"200")])
        self._opened.set()

    # Lanes the peer opens.

    def _is_unseen(self, ident: int) -> bool:
        """Whether *ident* is a stream of the peer's that this side has never seen, rather than one it dropped."""
        kind = ident & 3
        return ident in self._unseen or ident > self._newest.get(kind, kind - 4)

    def _see(self, ident: int) -> None:
        if ident in self._unseen:
            self._unseen.discard(ident)
            return
        kind = ident & 3
        newest = self._newest.get(kind, kind - 4)
        self._unseen.update(range(newest + 4, ident, 4))
        self._newest[kind] = ident

    def _opening(self, ident: int) -> None:
        """QUIC delivered bytes of *ident*. A bidirectional stream the peer opens starts its greeting's deadline here.

        HTTP/3 reports nothing of a WebTransport stream until its header is
        whole, and a stream with only its header holds a stream slot as well.
        """
        if (
            ident & 3 != (1 if self._client else 0)
            or ident == self._session
            or ident in self._lanes
            or ident in self._greetings
            or not self._is_unseen(ident)
        ):
            return
        self._greetings[ident] = _Greeting(anyio.current_time() + self.settings.greeting_timeout)

    def _stream_data(self, ident: int, data: bytes, ended: bool, session: int) -> None:
        if (lane := self._lanes.get(ident)) is not None:
            if data:
                lane._arrived(data)
            if ended:
                lane._ended()
                if lane._eof_sent:
                    self._forget(lane)
            return
        greeting = self._greetings.get(ident)
        if greeting is None or not greeting.begun:
            if (ident & 1) == (0 if self._client else 1) or not self._is_unseen(ident):
                # A lane this side dropped: its reset is on the way.
                return
            self._see(ident)
            # A unidirectional stream cannot carry a lane, which goes both ways.
            if ident & 2 or session != self._session:
                self._refuse(ident)
                return
            if greeting is None:
                greeting = self._greetings[ident] = _Greeting(anyio.current_time() + self.settings.greeting_timeout)
            greeting.begun = True
        pending = greeting.data
        pending += data
        if len(pending) >= PREFIX.size:
            flags, length = PREFIX.unpack_from(pending)
            if flags != UNCOMPRESSED or length > self.settings.greeting_limit:
                self._refuse(ident)
                return
            if len(pending) >= PREFIX.size + length:
                self._greeted(ident, pending, length, ended)
                return
        if ended:
            self._refuse(ident)

    def _greeted(self, ident: int, pending: bytearray, length: int, ended: bool) -> None:
        del self._greetings[ident]
        try:
            greeting = _greeting.decode(pending[PREFIX.size : PREFIX.size + length])
        except msgspec.DecodeError:
            self._refuse(ident)
            return
        self._quic.consume_stream_data(ident, PREFIX.size + length)
        lane = QuicLane(self, ident, greeting.label)
        try:
            self._accept_send.send_nowait(lane)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self._refuse(ident)
            return
        self._lanes[ident] = lane
        if rest := pending[PREFIX.size + length :]:
            lane._arrived(bytes(rest))
        if ended:
            lane._ended()

    def _deadline(self) -> float:
        return min(super()._deadline(), next((greeting.deadline for greeting in self._greetings.values()), math.inf))

    def _expire(self, now: float) -> None:
        super()._expire(now)
        for ident, greeting in list(self._greetings.items()):
            if greeting.deadline > now:
                return
            self._refuse(ident)

    def _settle(self, ident: int) -> None:
        """Count *ident* seen, so bytes still on the way open nothing."""
        self._greetings.pop(ident, None)
        if self._is_unseen(ident):
            self._see(ident)

    def _refuse(self, ident: int) -> None:
        self.refused += 1
        self._settle(ident)
        self._end_stream(ident, CANCELLED)

    # Events.

    def _quic_event(self, event: QuicEvent) -> None:
        super()._quic_event(event)
        if isinstance(event, StreamDataReceived):
            self._opening(event.stream_id)

    def _reset(self, ident: int, code: int) -> None:
        if ident == self._session:
            self._fail(anyio.BrokenResourceError("the peer reset the session: %#x" % (code,)))
        self._greetings.pop(ident, None)
        super()._reset(ident, code)

    def _http_event(self, event: H3Event) -> None:
        match event:
            case WebTransportStreamDataReceived(stream_id=ident, data=data, stream_ended=ended, session_id=session):
                self._stream_data(ident, data, ended, session)
            case HeadersReceived(stream_id=ident, headers=headers, stream_ended=ended, is_trailers=trailers):
                # A request, not a lane: it has no greeting.
                self._settle(ident)
                if not trailers:
                    self._headers(ident, dict(headers))
                if ended and ident == self._session:
                    self._fail(anyio.BrokenResourceError("the peer ended the session"))
            case DataReceived(stream_id=ident, data=data, stream_ended=ended):
                # Nothing reads a request's body, so its credit goes back at once.
                if data:
                    self._quic.consume_stream_data(ident, len(data))
                if ended and ident == self._session:
                    self._fail(anyio.BrokenResourceError("the peer ended the session"))
            case _:
                pass

    def _fail(self, failure: BaseException) -> None:
        self._greetings.clear()
        super()._fail(failure)


def dialing(
    host: str,
    port: int,
    configuration: QuicConfiguration,
    settings: Settings | None = None,
    authority: str | None = None,
    headers: Headers = (),
) -> AbstractAsyncContextManager[Transport]:
    """A WebTransport session to *host*, for the life of the block. See `quic.dialing`."""
    return quic.dialing(Transport, host, port, configuration, settings, authority, headers)


class TransportServer(quic.Server[Transport]):
    """Each WebTransport session a client opens on one UDP socket is a carrier."""

    connection: ClassVar[type[quic.Connection]] = Transport
