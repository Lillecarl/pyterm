"""Many byte streams over one, on HTTP/2, for a transport with no streams of its own.

`h2` does the framing, flow control, pings and resets; this module drives it
with anyio. Each stream is a gRPC call, so a real gRPC client or server can
be the far end of a lane: a POST with `te: trailers` and `content-type:
application/grpc`, answered at once with status 200, and ended by the server
with a `grpc-status` trailer. A lane the dialer opens is a call whose `:path`
is `/` and the label.

Only the dialer opens streams, as only an HTTP/2 client may. The dialer keeps
a few spare calls to `SPARE_PATH` open, and the listener opens a lane by
answering one with the label in `LABEL_HEADER`. A peer that answers a spare
without a label, such as a plain gRPC server, gets no more spares.

A gRPC load balancer passes each call but routes each on its own, so the
lanes of one mux do not stay together behind it. A carrier that crosses one
runs inside a single call: `pywire.tunnel`.

Two choices differ from a web server:

- A lane carries bytes both ways for as long as either side wants, like a
  gRPC bidirectional stream.
- The connection window is credited as bytes arrive and each stream's window
  as its reader consumes them. HTTP/2's connection window would otherwise let
  one stream nobody reads stop every other one. Memory stays bounded by the
  stream windows: `window` times `max_streams`.

Data leaves through one writer, which serializes a stream's bytes only when it
is about to send them. So window updates, pings and resets never queue behind
more than one batch of data.
"""

from __future__ import annotations

import contextlib
import enum
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote, unquote

import anyio
import anyio.abc
import anyio.lowlevel
import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
from anyio import TypedAttributeSet, typed_attribute
from h2.errors import ErrorCodes

from pywire.carrier import Lane
from pywire.signal import Signal

LINK_ERRORS: Final = (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError)

MAX_WINDOW: Final = 2**31 - 1
"""HTTP/2's largest flow-control window."""

DEFAULT_WINDOW: Final = 65535
"""The window HTTP/2 starts every connection and stream with."""

CONTENT_TYPE: Final = (b"content-type", b"application/grpc")
OPENED: Final = [(b":status", b"200"), CONTENT_TYPE]
FINISHED: Final = [(b"grpc-status", b"0")]
SPARE_PATH: Final = b"/pywire.Mux/Spare"
LABEL_HEADER: Final = b"pywire-label"
SESSION_HEADER: Final = b"pywire-session"
"""Names the session a carrier serves, so a balancer can send all its carriers to one backend."""

Headers = Sequence[tuple[bytes, bytes]]
"""Headers a dialer adds to every request it sends."""
SPARE_MIN_LIFE: Final = 1.0
"""Seconds a spare lives before a reset of it is replaced. A peer that resets one sooner refuses spares."""


class RequestAttribute(TypedAttributeSet):
    headers: Headers = typed_attribute()
    """The headers of the request that opened a stream: its gRPC call's, or its WebSocket's upgrade."""


def request(
    path: bytes, scheme: bytes = b"http", authority: bytes = b"pywire", extra: Headers = ()
) -> list[tuple[bytes, bytes]]:
    """The headers of a gRPC call to *path*, with *extra* after them."""
    return [
        (b":method", b"POST"),
        (b":scheme", scheme),
        (b":authority", authority),
        (b":path", path),
        (b"te", b"trailers"),
        CONTENT_TYPE,
        *extra,
    ]


def encode_label(label: str) -> bytes:
    """A label as a header value: percent-encoded, with `/` kept so a label can name a gRPC method."""
    return quote(label, safe="/").encode()


def decode_label(value: bytes) -> str:
    return unquote(value.decode("ascii", errors="replace"))


class Side(enum.Enum):
    DIALER = 1
    """The HTTP/2 client. Opens every stream."""
    LISTENER = 2
    """The HTTP/2 server. Opens a lane on a spare call."""


@dataclass(frozen=True, slots=True)
class Settings:
    window: int = 256 * 1024
    """Bytes the peer may send on one stream before this side's reader takes them."""
    send_buffer: int = 256 * 1024
    """Bytes one stream's `send` queues before it waits for the writer."""
    pending_opens: int = 64
    """Streams the peer opened that wait for `accept`. More are refused."""
    max_streams: int = 1024
    """Streams the peer may hold open at once. HTTP/2 refuses more."""
    batch: int = 64 * 1024
    """Bytes of data the writer joins into one send on the link."""
    linger: float = 5.0
    """Seconds a closing mux waits for its queued bytes to reach the link."""
    spares: int = 4
    """Calls the dialer keeps open for the listener to open lanes on. The listener's `open` waits for one."""
    spare_timeout: float = 10.0
    """Seconds the listener's `open` waits for a spare. A proxy can stop the spares for good, and nothing else says so."""


class MuxStream(Lane):
    """One stream of a `Mux`."""

    def __init__(self, mux: Mux, ident: int, label: str, requested: Headers = ()) -> None:
        self.mux = mux
        self.ident = ident
        self.label = label
        self.requested = tuple(requested)
        """The headers of the call that opened the stream, as `RequestAttribute.headers` gives them."""
        self._outbox = bytearray()
        self._eof_queued = False
        self._eof_sent = False
        self._inbox = bytearray()
        self._consumed = 0
        self._eof_received = False
        self._closed = False
        self._failure: BaseException | None = None
        self._changed = Signal()

    def __repr__(self) -> str:
        return f"<MuxStream {self.ident} {self.label!r}>"

    @property
    def extra_attributes(self) -> Mapping[Any, Callable[[], Any]]:  # Any: anyio's own signature
        return {RequestAttribute.headers: lambda: self.requested}

    def _check_send(self) -> None:
        if self._closed or self._eof_queued:
            raise anyio.ClosedResourceError
        if self._failure is not None:
            raise anyio.BrokenResourceError from self._failure

    async def send(self, item: bytes) -> None:
        await anyio.lowlevel.checkpoint()
        view = memoryview(item)
        limit = self.mux.settings.send_buffer
        while view:
            self._check_send()
            room = limit - len(self._outbox)
            if room <= 0:
                await self._changed.wait()
                continue
            self._outbox += view[:room]
            view = view[room:]
            self.mux._ready(self)

    def send_nowait(self, item: bytes) -> bool:
        if self._closed or self._eof_queued or self._failure is not None:
            return False
        if len(self._outbox) + len(item) > self.mux.settings.send_buffer:
            return False
        self._outbox += item
        self.mux._ready(self)
        return True

    async def receive(self, max_bytes: int = 65536) -> bytes:
        await anyio.lowlevel.checkpoint()
        while True:
            if self._closed:
                raise anyio.ClosedResourceError
            if self._inbox:
                data = bytes(self._inbox[:max_bytes])
                del self._inbox[:max_bytes]
                self._consumed += len(data)
                self._grant()
                return data
            if self._failure is not None:
                raise anyio.BrokenResourceError from self._failure
            if self._eof_received:
                raise anyio.EndOfStream
            await self._changed.wait()

    def _grant(self) -> None:
        """Give consumed bytes back to the sender, half a window at a time, to keep updates few."""
        if self._eof_received or self._failure is not None:
            return
        if self._consumed < self.mux.settings.window // 2:
            return
        self.mux._grant(self.ident, self._consumed)
        self._consumed = 0

    async def send_eof(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._check_send()
        self._eof_queued = True
        self.mux._ready(self)

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        if self._closed:
            return
        self._closed = True
        if self._eof_queued and self._eof_received and self._failure is None:
            # A goodbye both ways, not a reset: the writer sends what is queued and the EOF, then forgets the stream.
            if self._eof_sent:
                self.mux._forget(self)
        else:
            if self._failure is None:
                self.mux._reset(self.ident, ErrorCodes.CANCEL)
            self.mux._forget(self)
        self._changed.fire()

    def _arrived(self, data: bytes) -> None:
        if self._failure is not None:
            return
        self._inbox += data
        self._changed.fire()

    def _ended(self) -> None:
        self._eof_received = True
        self._changed.fire()

    def _break(self, failure: BaseException, *, discard: bool) -> None:
        """The stream is reset, or its link is gone. A reset discards what is unread; a lost link does not."""
        self._failure = failure
        if discard:
            self._inbox.clear()
        self._outbox.clear()
        self._changed.fire()


class Mux:
    """Streams over one link. Make one with `Mux.over`."""

    def __init__(self, link: anyio.abc.ByteStream, side: Side, settings: Settings, headers: Headers = ()) -> None:
        self.settings = settings
        self._extra = tuple(headers)
        self.refused = 0
        """Lanes the peer opened that this side reset, for want of room."""
        self._link = link
        self._side = side
        self._parked: dict[int, float] = {}
        """The dialer's spare calls that the listener has not answered, with when each was opened."""
        self._parking = side is Side.DIALER
        """The dialer offers spares. Off once the peer answers one without a label, or resets one at once."""
        self._spares: deque[int] = deque()
        """The listener's spare calls, oldest first."""
        self._spare = Signal()
        config = h2.config.H2Configuration(client_side=side is Side.DIALER, header_encoding=None)
        self._h2 = h2.connection.H2Connection(config)
        self._streams: dict[int, MuxStream] = {}
        self._sending: deque[MuxStream] = deque()
        self._outgoing = Signal()
        self._idle = False
        """The writer has sent everything `h2` holds. Only `_wake` and the writer change it."""
        self._flushed = Signal()
        self._writing = True
        """The writer task runs. Once it ends, nothing drains."""
        self._unreturned = 0
        """Connection window the peer's DATA used that this side has not given back."""
        self._read_out = b""
        """What `h2` queued while it read, such as a SETTINGS or PING ack: the writer sends it first."""
        self._room = Signal()
        """Fires when the peer may take another stream: one closed, or its limit rose."""
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[MuxStream](settings.pending_opens)
        self._pings: dict[bytes, anyio.Event] = {}
        self._failure: BaseException | None = None
        self._stopped = anyio.Event()

    @classmethod
    @asynccontextmanager
    async def over(
        cls, link: anyio.abc.ByteStream, side: Side, settings: Settings | None = None, headers: Headers = ()
    ) -> AsyncIterator[Mux]:
        """Run a mux on *link* for the life of the block, then flush it and close the link.

        Every call the dialer opens carries *headers*.
        """
        mux = cls(link, side, settings or Settings(), headers)
        mux._h2.initiate_connection()
        # No MAX_FRAME_SIZE above HTTP/2's 16 KiB: h2 4.4.1 applies a raised limit only from
        # its next `receive_data`, so a larger frame read with the peer's ACK fails the link.
        mux._h2.update_settings(
            {
                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: mux.settings.window,
                h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: mux.settings.max_streams,
            }
        )
        mux._h2.increment_flow_control_window(MAX_WINDOW - DEFAULT_WINDOW)
        mux._park()
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(mux._read)
            tasks.start_soon(mux._write)
            abandoned = True
            try:
                yield mux
                abandoned = False
            finally:
                with anyio.CancelScope(shield=True):
                    # A block left by cancellation or an error has its writer cancelled already:
                    # a drain would only wait out the linger.
                    if mux._failure is None and not abandoned:
                        with anyio.move_on_after(mux.settings.linger):
                            await mux._drain()
                        # Before the GOAWAY: a lane closed while it goes out would ask h2 to reset in its closed state.
                        mux._fail(anyio.ClosedResourceError("the mux closed"))
                        with contextlib.suppress(h2.exceptions.ProtocolError):
                            mux._h2.close_connection()
                        with contextlib.suppress(*LINK_ERRORS), anyio.move_on_after(mux.settings.linger):
                            await link.send(mux._read_out + mux._h2.data_to_send())
                    mux._fail(anyio.ClosedResourceError("the mux closed"))
                    tasks.cancel_scope.cancel()
                    await link.aclose()

    @property
    def failure(self) -> BaseException | None:
        """Why the mux stopped: the link broke, the peer broke the protocol, or it closed."""
        return self._failure

    async def stopped(self) -> BaseException:
        """Wait until the mux stops, and say why."""
        await self._stopped.wait()
        if self._failure is None:
            raise RuntimeError("the mux stopped with no failure")
        return self._failure

    async def open(self, label: str, headers: Headers = ()) -> MuxStream:
        """Open a lane named *label*. A dialer's call carries *headers* after the mux's own."""
        await anyio.lowlevel.checkpoint()
        if self._side is Side.LISTENER:
            return await self._claim(label)
        while True:
            self._check()
            if self._h2.open_outbound_streams < self._h2.remote_settings.max_concurrent_streams:
                break
            await self._room.wait()
        ident = self._h2.get_next_available_stream_id()
        sent = request(b"/" + encode_label(label), extra=(*self._extra, *headers))
        self._h2.send_headers(ident, sent)
        stream = self._streams[ident] = MuxStream(self, ident, label, sent)
        self._wake()
        return stream

    async def _claim(self, label: str) -> MuxStream:
        with anyio.move_on_after(self.settings.spare_timeout):
            while True:
                self._check()
                if self._spares:
                    break
                await self._spare.wait()
        if not self._spares:
            raise anyio.BrokenResourceError(f"no spare call came from the dialer in {self.settings.spare_timeout:g} s")
        ident = self._spares.popleft()
        self._h2.send_headers(ident, [*OPENED, (LABEL_HEADER, encode_label(label))])
        stream = self._streams[ident] = MuxStream(self, ident, label)
        self._wake()
        return stream

    def _park(self) -> None:
        """Open spare calls up to `Settings.spares`, leaving the dialer room for one lane of its own."""
        while (
            self._parking
            and self._failure is None
            and len(self._parked) < self.settings.spares
            and self._h2.open_outbound_streams + 1 < self._h2.remote_settings.max_concurrent_streams
        ):
            ident = self._h2.get_next_available_stream_id()
            self._h2.send_headers(ident, request(SPARE_PATH, extra=self._extra))
            self._parked[ident] = time.monotonic()
            self._wake()

    async def accept(self) -> MuxStream:
        try:
            return await self._accept_receive.receive()
        except anyio.EndOfStream:
            self._check()
            raise

    async def ping(self) -> float:
        """Seconds a ping takes to come back. It passes queued data."""
        self._check()
        nonce = os.urandom(8)
        answered = self._pings[nonce] = anyio.Event()
        start = time.monotonic()
        self._h2.ping(nonce)
        self._wake()
        await answered.wait()
        self._check()
        return time.monotonic() - start

    def _wake(self) -> None:
        self._idle = False
        self._outgoing.fire()

    def _check(self) -> None:
        if self._failure is not None:
            raise anyio.BrokenResourceError from self._failure

    def _ready(self, stream: MuxStream) -> None:
        if stream not in self._sending:
            self._sending.append(stream)
        self._wake()

    def _grant(self, ident: int, amount: int) -> None:
        with contextlib.suppress(h2.exceptions.StreamClosedError, KeyError):
            self._h2.increment_flow_control_window(amount, ident)
            self._wake()

    def _reset(self, ident: int, code: ErrorCodes) -> None:
        with contextlib.suppress(h2.exceptions.StreamClosedError, KeyError):
            self._h2.reset_stream(ident, code)
            self._wake()

    def _forget(self, stream: MuxStream) -> None:
        if self._streams.get(stream.ident) is stream:
            del self._streams[stream.ident]
        with contextlib.suppress(ValueError):
            self._sending.remove(stream)
        self._room.fire()
        self._park()

    async def _drain(self) -> None:
        self._wake()
        # A cancellation from outside can end the writer mid-drain: its tasks are not shielded.
        while self._writing and self._failure is None and (self._sending or not self._idle):
            await self._flushed.wait()

    def _serialize(self) -> None:
        """Turn queued stream bytes into DATA frames, a frame per stream in turn, up to one batch."""
        size = 0
        blocked: list[MuxStream] = []
        while self._sending and size < self.settings.batch:
            stream = self._sending.popleft()
            if stream._outbox:
                allowed = min(
                    len(stream._outbox),
                    self._h2.local_flow_control_window(stream.ident),
                    self._h2.max_outbound_frame_size,
                )
                if allowed == 0:
                    blocked.append(stream)
                    continue
                self._h2.send_data(stream.ident, bytes(stream._outbox[:allowed]))
                del stream._outbox[:allowed]
                size += allowed
                stream._changed.fire()
            if not stream._outbox and stream._eof_queued and not stream._eof_sent:
                if self._side is Side.DIALER:
                    self._h2.end_stream(stream.ident)
                else:
                    self._h2.send_headers(stream.ident, FINISHED, end_stream=True)
                stream._eof_sent = True
                if stream._eof_received:
                    self._forget(stream)
            if stream._outbox:
                self._sending.append(stream)
        self._sending.extend(blocked)

    async def _write(self) -> None:
        try:
            while self._failure is None:
                out, self._read_out = self._read_out, b""
                self._serialize()
                out += self._h2.data_to_send()
                if not out:
                    self._idle = True
                    self._flushed.fire()
                    await self._outgoing.wait()
                    continue
                await self._link.send(out)
        except LINK_ERRORS as exc:
            self._fail(exc)
            with anyio.CancelScope(shield=True):
                await self._link.aclose()
        finally:
            self._writing = False
            self._flushed.fire()

    async def _read(self) -> None:
        try:
            while self._failure is None:
                opened = False
                for event in self._h2.receive_data(await self._link.receive()):
                    self._dispatch(event)
                    opened = opened or isinstance(event, (h2.events.WindowUpdated, h2.events.RemoteSettingsChanged))
                if out := self._h2.data_to_send():
                    self._read_out += out
                if out or (opened and self._sending):
                    self._wake()
        except (*LINK_ERRORS, h2.exceptions.ProtocolError) as exc:
            self._fail(exc)
        # The peer learns of a failure only when the link goes.
        with anyio.CancelScope(shield=True):
            await self._link.aclose()

    def _dispatch(self, event: h2.events.Event) -> None:
        """Act on one event. Never awaits: the link waits on nothing a stream does."""
        match event:
            case h2.events.RequestReceived(stream_id=ident, headers=headers):
                self._opened(ident, dict(headers or []))
            case h2.events.ResponseReceived(stream_id=ident, headers=headers) if ident in self._parked:
                self._answered(ident, dict(headers or []))
            case (
                h2.events.ResponseReceived(stream_id=ident, headers=headers)
                | h2.events.TrailersReceived(stream_id=ident, headers=headers)
            ):
                self._status(ident, dict(headers or []))
            case h2.events.DataReceived(stream_id=ident, data=data, flow_controlled_length=length):
                # Given back in halves of the window, as a stream's is: a WINDOW_UPDATE per DATA frame
                # cost a frame, and a writer's turn, for every message read.
                self._unreturned += length
                if self._unreturned >= MAX_WINDOW // 2:
                    self._h2.increment_flow_control_window(self._unreturned)
                    self._unreturned = 0
                if (stream := self._streams.get(ident)) is not None:
                    stream._arrived(data)
            case h2.events.StreamEnded(stream_id=ident):
                if (stream := self._streams.get(ident)) is not None:
                    stream._ended()
                    if stream._eof_sent:
                        self._forget(stream)
            case h2.events.StreamReset(stream_id=ident, error_code=code):
                # A refused spare came before the peer's stream limit did: `_park` heeds it on the next room.
                if (parked := self._parked.pop(ident, None)) is not None and code != ErrorCodes.REFUSED_STREAM:
                    self._lost_spare(parked)
                with contextlib.suppress(ValueError):
                    self._spares.remove(ident)
                if (stream := self._streams.get(ident)) is not None:
                    self._forget(stream)
                    stream._break(anyio.BrokenResourceError(f"the peer reset stream {ident}: {code!r}"), discard=True)
            case h2.events.PingAckReceived(ping_data=nonce):
                if (answered := self._pings.pop(bytes(nonce or b""), None)) is not None:
                    answered.set()
            case h2.events.RemoteSettingsChanged():
                self._room.fire()
                self._park()
            case h2.events.WindowUpdated():
                self._room.fire()
            case h2.events.ConnectionTerminated(error_code=code):
                self._fail(anyio.BrokenResourceError(f"the peer closed the connection: {code!r}"))
            case _:
                pass

    def _opened(self, ident: int, headers: dict[bytes, bytes]) -> None:
        path = headers.get(b":path", b"/")
        if path == SPARE_PATH:
            self._spares.append(ident)
            self._spare.fire()
            return
        if self._arrived(MuxStream(self, ident, decode_label(path.removeprefix(b"/")), tuple(headers.items()))):
            self._h2.send_headers(ident, OPENED)

    def _status(self, ident: int, headers: dict[bytes, bytes]) -> None:
        """Break a call that failed: a gRPC status other than 0, or an HTTP one other than 200 from a proxy.

        A proxy that finds no backend answers 502 with a page of its own, which must not reach the lane as data.
        """
        if (stream := self._streams.get(ident)) is None:
            return
        if (http := headers.get(b":status", b"200")) != b"200":
            self._reset(ident, ErrorCodes.CANCEL)
            stream._break(anyio.BrokenResourceError(f"HTTP status {http.decode()}"), discard=True)
            return
        status = headers.get(b"grpc-status")
        if status is None or status == b"0":
            return
        message = unquote(headers.get(b"grpc-message", b"").decode("ascii", errors="replace"))
        stream._break(anyio.BrokenResourceError(f"grpc-status {status.decode()}: {message}"), discard=False)

    def _lost_spare(self, parked: float) -> None:
        """Replace a spare that something reset, such as a proxy's idle timeout. One reset at once is a refusal."""
        if time.monotonic() - parked < SPARE_MIN_LIFE:
            self._parking = False
        self._park()

    def _answered(self, ident: int, headers: dict[bytes, bytes]) -> None:
        """The listener answered a spare call: with a label it opened a lane; without one it knows no spares."""
        del self._parked[ident]
        label = headers.get(LABEL_HEADER)
        if label is None:
            self._parking = False
            self._reset(ident, ErrorCodes.CANCEL)
            return
        self._arrived(MuxStream(self, ident, decode_label(label)))
        self._park()

    def _arrived(self, stream: MuxStream) -> bool:
        """Queue a lane the peer opened for `accept`, or refuse it for want of room."""
        if len(self._streams) >= self.settings.max_streams:
            self._refuse(stream.ident)
            return False
        try:
            self._accept_send.send_nowait(stream)
        except anyio.WouldBlock:
            self._refuse(stream.ident)
            return False
        self._streams[stream.ident] = stream
        return True

    def _refuse(self, ident: int) -> None:
        self.refused += 1
        self._h2.reset_stream(ident, ErrorCodes.REFUSED_STREAM)

    def _fail(self, failure: BaseException) -> None:
        if self._failure is not None:
            return
        self._failure = failure
        self._stopped.set()
        for stream in self._streams.values():
            stream._break(failure, discard=False)
        self._streams.clear()
        self._sending.clear()
        self._parked.clear()
        self._spares.clear()
        self._spare.fire()
        self._accept_send.close()
        for answered in self._pings.values():
            answered.set()
        self._pings.clear()
        self._outgoing.fire()
        self._flushed.fire()
        self._room.fire()


class MuxArrivals:
    """Each connection a listener takes becomes a carrier, with the mux over it."""

    def __init__(self, listener: anyio.abc.Listener[anyio.abc.ByteStream], settings: Settings | None = None) -> None:
        self._listener = listener
        self._settings = settings

    async def accept(self) -> AbstractAsyncContextManager[Mux]:
        try:
            link = await self._listener.accept()
        except anyio.ClosedResourceError:
            raise anyio.BrokenResourceError("the listener closed") from None
        return Mux.over(link, Side.LISTENER, self._settings)
