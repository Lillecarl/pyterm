"""Lanes as WebTransport streams, over HTTP/3 on QUIC.

The dialer opens a WebTransport session with an extended CONNECT to `PATH`
(`:protocol webtransport`), and the listener answers 200. Each lane is a
bidirectional stream of that session, and either side opens one. A stream
has no name, so its first bytes are a `Greeting`: msgspec in one gRPC
Length-Prefixed-Message, as `pywire.sockets` greets.

QUIC gives each stream credit of its own. aioquic credits data as it
arrives, so the fork's `manual_stream_flow_control` is on, and a lane gives
credit back as its reader takes bytes: a lane nobody reads stops only
itself. Connection credit goes back on arrival, as in `pywire.mux`.

aioquic does the protocol without I/O; this module drives it with anyio over
UDP. A browser's `WebTransport` reaches a `TransportServer` the same way.
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Final

import anyio
import anyio.abc
import anyio.lowlevel
import msgspec
from aioquic.buffer import Buffer
from aioquic.h3.connection import H3_ALPN, ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, H3Event, HeadersReceived, WebTransportStreamDataReceived
from aioquic.quic.configuration import SMALLEST_MAX_DATAGRAM_SIZE, QuicConfiguration
from aioquic.quic.connection import NetworkAddress, QuicConnection
from aioquic.quic.events import (
    ConnectionIdIssued,
    ConnectionIdRetired,
    ConnectionTerminated,
    QuicEvent,
    StopSendingReceived,
    StreamReset,
)
from aioquic.quic.packet import QuicPacketType, pull_quic_header

from pywire.carrier import Lane
from pywire.framing import PREFIX, UNCOMPRESSED, frame
from pywire.mux import LINK_ERRORS
from pywire.signal import Signal

PATH: Final = b"/pywire.Mux/Transport"

CANCELLED: Final = 0x52E4A40FA8DB
"""WebTransport's application error 0, as HTTP/3 carries it on a stream (draft-ietf-webtrans-http3)."""

MAX_DATAGRAM_FRAME: Final = 65536
"""WebTransport needs QUIC datagrams on, though no lane sends one."""

Send = Callable[[bytes, NetworkAddress], Awaitable[None]]


class Greeting(msgspec.Struct, frozen=True, tag="greeting"):
    label: str


_greeting = msgspec.msgpack.Decoder(Greeting)


@dataclass(frozen=True, slots=True)
class Settings:
    window: int = 256 * 1024
    """Bytes the peer may send on one lane before this side's reader takes them."""
    send_buffer: int = 256 * 1024
    """Bytes one lane's `send` queues before it waits for the writer."""
    backlog: int = 64 * 1024
    """Bytes of one lane that QUIC holds unsent before the writer gives it more."""
    batch: int = 64 * 1024
    """Bytes the writer gives QUIC from all lanes before it sends datagrams."""
    pending_opens: int = 64
    """Lanes the peer opened that wait for `accept`, and sessions that wait at a server. More are refused."""
    greeting_limit: int = 4096
    """Bytes a lane's greeting may take."""
    linger: float = 5.0
    """Seconds a closing carrier waits for its queued bytes to leave."""
    handshake_timeout: float = 10.0
    """Seconds a dialer waits for the QUIC handshake and the session's answer."""
    keepalive: float = 15.0
    """Seconds of silence after which this side pings. QUIC closes a connection quiet for its `idle_timeout`."""


def configured(configuration: QuicConfiguration, settings: Settings, *, is_client: bool) -> QuicConfiguration:
    """*configuration*, which holds the TLS side, with what this module needs of QUIC and HTTP/3."""
    return dataclasses.replace(
        configuration,
        is_client=is_client,
        alpn_protocols=H3_ALPN,
        max_datagram_frame_size=MAX_DATAGRAM_FRAME,
        manual_stream_flow_control=True,
        max_stream_data=settings.window,
    )


class TransportLane(Lane):
    """One WebTransport stream of a `Transport`."""

    def __init__(self, transport: Transport, ident: int, label: str) -> None:
        self.transport = transport
        self.ident = ident
        self.label = label
        self._outbox = bytearray()
        self._eof_queued = False
        self._eof_sent = False
        self._inbox = bytearray()
        self._eof_received = False
        self._closed = False
        self._failure: BaseException | None = None
        self._stopped: BaseException | None = None
        """The peer stopped reading: this side's sending is over, and its reading goes on."""
        self._changed = Signal()

    def __repr__(self) -> str:
        return f"<TransportLane {self.ident} {self.label!r}>"

    def _check_send(self) -> None:
        if self._closed or self._eof_queued:
            raise anyio.ClosedResourceError
        if (failure := self._failure or self._stopped) is not None:
            raise anyio.BrokenResourceError from failure

    async def send(self, item: bytes) -> None:
        await anyio.lowlevel.checkpoint()
        view = memoryview(item)
        limit = self.transport.settings.send_buffer
        while view:
            self._check_send()
            room = limit - len(self._outbox)
            if room <= 0:
                await self._changed.wait()
                continue
            self._outbox += view[:room]
            view = view[room:]
            self.transport._ready(self)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        await anyio.lowlevel.checkpoint()
        while True:
            if self._closed:
                raise anyio.ClosedResourceError
            if self._inbox:
                data = bytes(self._inbox[:max_bytes])
                del self._inbox[:max_bytes]
                self.transport._consume(self.ident, len(data))
                return data
            if self._failure is not None:
                raise anyio.BrokenResourceError from self._failure
            if self._eof_received:
                raise anyio.EndOfStream
            await self._changed.wait()

    async def send_eof(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._check_send()
        self._eof_queued = True
        self.transport._ready(self)

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        if self._closed:
            return
        self._closed = True
        if self._eof_queued and self._eof_received and self._failure is None and self._stopped is None:
            # A goodbye both ways: the writer sends what is queued and the EOF, then forgets the lane.
            if self._eof_sent:
                self.transport._forget(self)
        else:
            self.transport._abandon(self)
        self._changed.fire()

    def _arrived(self, data: bytes) -> None:
        if self._failure is not None:
            return
        self._inbox += data
        self._changed.fire()

    def _ended(self) -> None:
        self._eof_received = True
        self._changed.fire()

    def _stop(self, failure: BaseException) -> None:
        self._stopped = failure
        self._outbox.clear()
        self._changed.fire()

    def _break(self, failure: BaseException, *, discard: bool) -> None:
        """The peer reset the lane, or the connection is gone. A reset discards what is unread; a lost link does not."""
        self._failure = failure
        if discard:
            self._inbox.clear()
        self._outbox.clear()
        self._changed.fire()


class Transport:
    """The lanes of one WebTransport session. Dial one with `dialing`; a `TransportServer` accepts them."""

    def __init__(
        self,
        quic: QuicConnection,
        send: Send,
        settings: Settings,
        server: TransportServer | None = None,
    ) -> None:
        self.settings = settings
        self.refused = 0
        """Lanes the peer opened that this side reset: for want of room, or for a bad greeting."""
        self._quic = quic
        self._h3 = H3Connection(quic, enable_webtransport=True)
        self._send = send
        self._server = server
        self._client = quic.configuration.is_client
        self._cids: set[bytes] = set()
        """The connection ids the server routes to this transport."""
        self._session: int | None = None
        self._opened = anyio.Event()
        """The session is open, or the transport failed first."""
        self._lanes: dict[int, TransportLane] = {}
        self._greetings: dict[int, bytearray] = {}
        """The first bytes of streams the peer opened, until their greeting is whole."""
        self._newest: dict[int, int] = {}
        """The peer's newest stream of each kind (`ident & 3`). One above it is new; one below it, only if unseen."""
        self._unseen: set[int] = set()
        """The peer's streams below the newest that QUIC has not delivered yet: they arrive out of order."""
        self._written: set[int] = set()
        """Streams given data that QUIC may still hold unsent."""
        self._sending: deque[TransportLane] = deque()
        self._outgoing = Signal()
        self._idle = False
        """The writer sent everything QUIC would send. Only `_wake` and the writer change it."""
        self._flushed = Signal()
        self._writing = True
        self._transmitting = anyio.Lock()
        self._last_sent = anyio.current_time()
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[TransportLane](
            settings.pending_opens
        )
        self._failure: BaseException | None = None

    @property
    def failure(self) -> BaseException | None:
        """Why the carrier stopped: the connection closed, failed, or timed out."""
        return self._failure

    async def open(self, label: str) -> TransportLane:
        await anyio.lowlevel.checkpoint()
        self._check()
        if self._session is None:
            raise RuntimeError("the session is not open")
        ident = self._h3.create_webtransport_stream(self._session)
        self._quic.send_stream_data(ident, frame(msgspec.msgpack.encode(Greeting(label))))
        lane = self._lanes[ident] = TransportLane(self, ident, label)
        self._wake()
        return lane

    async def accept(self) -> TransportLane:
        try:
            return await self._accept_receive.receive()
        except anyio.EndOfStream:
            self._check()
            raise anyio.BrokenResourceError("the carrier closed") from None

    async def abort(self) -> None:
        """Close the connection at once, with nothing queued sent: every lane breaks, on both sides."""
        if self._failure is None:
            self._quic.close(error_code=ErrorCode.H3_INTERNAL_ERROR, reason_phrase="aborted")
            with contextlib.suppress(*LINK_ERRORS):
                await self._transmit()
        self._fail(anyio.BrokenResourceError("the carrier was aborted"))

    def _check(self) -> None:
        if self._failure is not None:
            raise anyio.BrokenResourceError(str(self._failure)) from self._failure

    def _wake(self) -> None:
        self._idle = False
        self._outgoing.fire()

    def _ready(self, lane: TransportLane) -> None:
        if lane not in self._sending:
            self._sending.append(lane)
        self._wake()

    def _consume(self, ident: int, amount: int) -> None:
        if self._failure is None:
            self._quic.consume_stream_data(ident, amount)
            self._wake()

    def _forget(self, lane: TransportLane) -> None:
        if self._lanes.get(lane.ident) is lane:
            del self._lanes[lane.ident]
        with contextlib.suppress(ValueError):
            self._sending.remove(lane)

    def _abandon(self, lane: TransportLane) -> None:
        """End both ways of a lane its holder closed early. Both calls do nothing on a stream QUIC finished."""
        self._forget(lane)
        if self._failure is None:
            self._end_stream(lane.ident)

    def _end_stream(self, ident: int) -> None:
        if self._quic.can_send_stream_data(ident):
            self._quic.reset_stream(ident, CANCELLED)
        self._quic.stop_stream(ident, CANCELLED)
        self._wake()

    # The session.

    async def _connect(self, authority: str) -> None:
        self._session = self._quic.get_next_available_stream_id()
        self._h3.send_headers(
            self._session,
            [
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":scheme", b"https"),
                (b":authority", authority.encode()),
                (b":path", PATH),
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

    def _is_new(self, ident: int) -> bool:
        """Whether *ident* is a stream of the peer's that this side has never seen, rather than one it dropped."""
        if ident in self._unseen:
            self._unseen.discard(ident)
            return True
        kind = ident & 3
        newest = self._newest.get(kind, kind - 4)
        if ident <= newest:
            return False
        self._unseen.update(range(newest + 4, ident, 4))
        self._newest[kind] = ident
        return True

    def _stream_data(self, ident: int, data: bytes, ended: bool, session: int) -> None:
        if (lane := self._lanes.get(ident)) is not None:
            if data:
                lane._arrived(data)
            if ended:
                lane._ended()
                if lane._eof_sent:
                    self._forget(lane)
            return
        if ident not in self._greetings:
            if (ident & 1) == (0 if self._client else 1) or not self._is_new(ident):
                # A lane this side dropped: its reset is on the way.
                return
            # A unidirectional stream cannot carry a lane, which goes both ways.
            if ident & 2 or session != self._session:
                self._refuse(ident)
                return
        pending = self._greetings.setdefault(ident, bytearray())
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
        lane = TransportLane(self, ident, greeting.label)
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

    def _refuse(self, ident: int) -> None:
        self.refused += 1
        self._greetings.pop(ident, None)
        self._end_stream(ident)

    # Events.

    def _datagram(self, data: bytes, addr: NetworkAddress) -> None:
        if self._failure is not None:
            return
        try:
            self._quic.receive_datagram(data, addr, now=anyio.current_time())
            self._handle_events()
        except Exception as exc:
            self._broke(exc)
        self._wake()

    def _broke(self, exc: Exception) -> None:
        """Close this connection on an error nobody expected. On a server, the other connections go on."""
        self._quic.close(error_code=ErrorCode.H3_INTERNAL_ERROR, reason_phrase=type(exc).__name__)
        failure = anyio.BrokenResourceError("the connection failed: %r" % (exc,))
        failure.__cause__ = exc
        self._fail(failure)

    def _handle_events(self) -> None:
        """Act on what QUIC and HTTP/3 report. Never awaits: the connection waits on nothing a lane does."""
        while (event := self._quic.next_event()) is not None:
            self._quic_event(event)
            for http in self._h3.handle_event(event):
                self._http_event(http)

    def _quic_event(self, event: QuicEvent) -> None:
        # HTTP/3 reports no reset of a WebTransport stream, so QUIC's own events break lanes.
        match event:
            case StreamReset(stream_id=ident, error_code=code):
                if ident == self._session:
                    self._fail(anyio.BrokenResourceError("the peer reset the session: %#x" % (code,)))
                self._greetings.pop(ident, None)
                if (lane := self._lanes.get(ident)) is not None:
                    self._forget(lane)
                    lane._break(anyio.BrokenResourceError("the peer reset lane %d: %#x" % (ident, code)), discard=True)
            case StopSendingReceived(stream_id=ident, error_code=code):
                if (lane := self._lanes.get(ident)) is not None:
                    with contextlib.suppress(ValueError):
                        self._sending.remove(lane)
                    lane._stop(anyio.BrokenResourceError("the peer stopped reading lane %d: %#x" % (ident, code)))
            case ConnectionIdIssued(connection_id=cid):
                self._route(cid)
            case ConnectionIdRetired(connection_id=cid):
                self._unroute(cid)
            case ConnectionTerminated(error_code=code, reason_phrase=reason):
                self._fail(anyio.BrokenResourceError("the connection closed: %#x %s" % (code, reason)))
            case _:
                pass

    def _http_event(self, event: H3Event) -> None:
        match event:
            case WebTransportStreamDataReceived(stream_id=ident, data=data, stream_ended=ended, session_id=session):
                self._stream_data(ident, data, ended, session)
            case HeadersReceived(stream_id=ident, headers=headers, stream_ended=ended, is_trailers=trailers):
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

    # The writer.

    def _serialize(self) -> None:
        """Give QUIC the lanes' queued bytes, a lane at a time, while it holds little of each unsent."""
        moved = 0
        blocked: list[TransportLane] = []
        while self._sending and moved < self.settings.batch:
            lane = self._sending.popleft()
            if lane._outbox:
                room = self.settings.backlog - self._quic.get_stream_send_backlog(lane.ident)
                if room <= 0:
                    blocked.append(lane)
                    continue
                chunk = bytes(lane._outbox[:room])
                del lane._outbox[:room]
                self._quic.send_stream_data(lane.ident, chunk)
                self._written.add(lane.ident)
                moved += len(chunk)
                lane._changed.fire()
            if not lane._outbox and lane._eof_queued and not lane._eof_sent:
                self._quic.send_stream_data(lane.ident, b"", end_stream=True)
                lane._eof_sent = True
                if lane._eof_received:
                    self._forget(lane)
            if lane._outbox:
                self._sending.append(lane)
        self._sending.extend(blocked)

    async def _transmit(self) -> bool:
        """Send what QUIC has to send now. Whether there was any."""
        async with self._transmitting:
            datagrams = self._quic.datagrams_to_send(now=anyio.current_time())
            for data, addr in datagrams:
                await self._send(data, addr)
        if datagrams:
            self._last_sent = anyio.current_time()
        return bool(datagrams)

    async def _write(self) -> None:
        try:
            await self._pump()
        except LINK_ERRORS as exc:
            self._fail(exc)
            return
        except Exception as exc:
            self._broke(exc)
        finally:
            self._writing = False
            self._flushed.fire()
        # The close a failure queued, such as `_broke`'s. Best effort: the connection is over either way.
        with contextlib.suppress(Exception):
            await self._transmit()

    async def _pump(self) -> None:
        while self._failure is None:
            self._serialize()
            if await self._transmit():
                continue
            self._idle = True
            self._flushed.fire()
            timer = self._quic.get_timer()
            ping_at = self._last_sent + self.settings.keepalive
            wake_at = min(ping_at, math.inf if timer is None else timer)
            with anyio.move_on_after(wake_at - anyio.current_time()) as waited:
                await self._outgoing.wait()
            if not waited.cancelled_caught:
                continue
            now = anyio.current_time()
            if timer is not None and timer <= now:
                self._quic.handle_timer(now=now)
                self._handle_events()
            if ping_at <= now:
                self._quic.send_ping(0)
                # A ping QUIC cannot send yet must not be queued again on every pass.
                self._last_sent = now

    def _unsent(self) -> bool:
        self._written = {ident for ident in self._written if self._quic.get_stream_send_backlog(ident)}
        return bool(self._written)

    async def _drain(self) -> None:
        self._wake()
        while self._writing and self._failure is None and (self._sending or not self._idle or self._unsent()):
            await self._flushed.wait()

    async def _finish(self, abandoned: bool) -> None:
        """Send what is queued, unless the block was left by an error, then close the connection.

        The drain waits until the bytes were sent once, not acknowledged: a
        loss just before the close loses a lane's last bytes.
        """
        with anyio.CancelScope(shield=True):
            if self._failure is None and not abandoned:
                with anyio.move_on_after(self.settings.linger):
                    await self._drain()
            if self._failure is None:
                self._quic.close(error_code=ErrorCode.H3_NO_ERROR)
                with contextlib.suppress(*LINK_ERRORS), anyio.move_on_after(self.settings.linger):
                    await self._transmit()
            self._fail(anyio.ClosedResourceError("the carrier closed"))

    @asynccontextmanager
    async def _held(self) -> AsyncIterator[Transport]:
        abandoned = True
        try:
            yield self
            abandoned = False
        finally:
            await self._finish(abandoned)

    # Routing, on a server.

    def _route(self, cid: bytes) -> None:
        if self._server is not None and self._failure is None:
            self._cids.add(cid)
            self._server._routes[cid] = self

    def _unroute(self, cid: bytes) -> None:
        self._cids.discard(cid)
        if self._server is not None and self._server._routes.get(cid) is self:
            del self._server._routes[cid]

    def _fail(self, failure: BaseException) -> None:
        if self._failure is not None:
            return
        self._failure = failure
        for lane in self._lanes.values():
            lane._break(failure, discard=False)
        self._lanes.clear()
        self._greetings.clear()
        self._sending.clear()
        self._accept_send.close()
        for cid in list(self._cids):
            self._unroute(cid)
        self._opened.set()
        self._outgoing.fire()
        self._flushed.fire()


@asynccontextmanager
async def dialing(
    host: str,
    port: int,
    configuration: QuicConfiguration,
    settings: Settings | None = None,
    authority: str | None = None,
) -> AsyncIterator[Transport]:
    """A WebTransport session to *host*, for the life of the block.

    *configuration* holds the TLS side: `server_name`, and `cadata` or
    `verify_mode`. *authority* goes in the CONNECT's `:authority`, *host* by
    default.
    """
    settings = settings or Settings()
    quic = QuicConnection(configuration=configured(configuration, settings, is_client=True))
    refused: Exception | None = None
    async with await anyio.create_connected_udp_socket(host, port) as socket, anyio.create_task_group() as tasks:
        addr = socket.extra(anyio.abc.SocketAttribute.remote_address)

        async def send(data: bytes, _addr: NetworkAddress) -> None:
            await socket.send(data)

        transport = Transport(quic, send, settings)
        quic.connect(addr, now=anyio.current_time())
        tasks.start_soon(transport._write)
        tasks.start_soon(_read, socket, addr, transport)
        try:
            with anyio.fail_after(settings.handshake_timeout):
                await transport._connect(authority or host)
        except (anyio.BrokenResourceError, TimeoutError) as exc:
            # Raised outside the task group, which would wrap it in a group of its own.
            refused = exc
            await transport._finish(abandoned=True)
            tasks.cancel_scope.cancel()
        except BaseException:
            # A cancelled dial still tells the server, which would otherwise wait out its idle timeout.
            await transport._finish(abandoned=True)
            raise
        else:
            try:
                async with transport._held():
                    yield transport
            finally:
                tasks.cancel_scope.cancel()
    if refused is not None:
        raise refused


async def _read(socket: anyio.abc.ConnectedUDPSocket, addr: NetworkAddress, transport: Transport) -> None:
    try:
        async for data in socket:
            transport._datagram(data, addr)
    except LINK_ERRORS as exc:
        transport._fail(exc)


class TransportServer:
    """Each WebTransport session a client opens on one UDP socket is a carrier."""

    def __init__(
        self,
        socket: anyio.abc.UDPSocket,
        configuration: QuicConfiguration,
        settings: Settings,
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        self.settings = settings
        self.refused = 0
        """Sessions answered 503 for want of room."""
        self._socket = socket
        self._configuration = configured(configuration, settings, is_client=False)
        self._tasks = tasks
        self._routes: dict[bytes, Transport] = {}
        """Each connection by every connection id it answers to."""
        self._sending = anyio.Lock()
        self._arrivals_send, self._arrivals_receive = anyio.create_memory_object_stream[Transport](
            settings.pending_opens
        )

    @classmethod
    @asynccontextmanager
    async def serving(
        cls,
        socket: anyio.abc.UDPSocket,
        configuration: QuicConfiguration,
        settings: Settings | None = None,
    ) -> AsyncIterator[TransportServer]:
        """Take sessions on *socket* for the life of the block. *configuration* holds the certificate and its key."""
        async with anyio.create_task_group() as tasks:
            server = cls(socket, configuration, settings or Settings(), tasks)
            tasks.start_soon(server._receive)
            try:
                yield server
            finally:
                with anyio.CancelScope(shield=True):
                    server._arrivals_send.close()
                    for transport in set(server._routes.values()):
                        await transport.abort()
                    tasks.cancel_scope.cancel()
                    await socket.aclose()

    async def accept(self) -> AbstractAsyncContextManager[Transport]:
        """The next session, whose block closes it."""
        try:
            transport = await self._arrivals_receive.receive()
        except anyio.EndOfStream:
            raise anyio.BrokenResourceError("the server closed") from None
        return transport._held()

    def _arrived(self, transport: Transport) -> bool:
        try:
            self._arrivals_send.send_nowait(transport)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self.refused += 1
            return False
        return True

    async def _send(self, data: bytes, addr: NetworkAddress) -> None:
        async with self._sending:
            await self._socket.sendto(data, *addr[:2])

    async def _receive(self) -> None:
        async for data, addr in self._socket:
            self._datagram(data, addr)

    def _datagram(self, data: bytes, addr: NetworkAddress) -> None:
        """Hand a datagram to its connection, by its destination connection id, or start one for a client's first."""
        try:
            header = pull_quic_header(Buffer(data=data), host_cid_length=self._configuration.connection_id_length)
        except ValueError:
            return
        transport = self._routes.get(header.destination_cid)
        if transport is None:
            if (
                header.packet_type != QuicPacketType.INITIAL
                or len(data) < SMALLEST_MAX_DATAGRAM_SIZE
                or header.version not in self._configuration.supported_versions
            ):
                return
            quic = QuicConnection(
                configuration=self._configuration,
                original_destination_connection_id=header.destination_cid,
            )
            transport = Transport(quic, self._send, self.settings, self)
            transport._route(header.destination_cid)
            transport._route(quic.host_cid)
            self._tasks.start_soon(transport._write)
        transport._datagram(data, addr)
