"""A QUIC connection with HTTP/3 on it, driven by anyio over UDP, for carriers whose lanes are QUIC streams.

aioquic does the protocol without I/O. A `Connection` feeds it datagrams,
sends what it returns and runs its timers; a subclass says what the
streams mean: `tether.webtransport` or `tether.calls`.

QUIC gives each stream credit of its own. aioquic credits data as it
arrives, so the fork's `manual_stream_flow_control` is on, and a lane gives
credit back as its reader takes bytes: a lane nobody reads stops only
itself. Connection credit goes back on arrival, as in `tether.mux`.

aioquic takes every byte it is given into memory. So the writer gives QUIC
a lane's bytes only while QUIC holds less than `Settings.backlog` of that
lane unsent, which the fork's `get_stream_send_backlog` tells.
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import os
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import ClassVar

import anyio
import anyio.abc
import anyio.lowlevel
from aioquic.buffer import Buffer
from aioquic.h3.connection import H3_ALPN, ErrorCode, H3Connection
from aioquic.h3.events import H3Event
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
from aioquic.quic.packet import (
    QuicPacketType,
    encode_quic_retry,
    encode_quic_version_negotiation,
    pull_quic_header,
)
from aioquic.quic.retry import QuicRetryTokenHandler

from tether.carrier import Lane
from tether.mux import LINK_ERRORS
from tether.signal import Signal
from tether.wire import Headers

Send = Callable[[bytes, NetworkAddress], Awaitable[None]]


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
    """Lanes the peer opened that wait for `accept`, and carriers that wait at a server. More are refused."""
    linger: float = 5.0
    """Seconds a closing carrier waits for the peer to acknowledge its queued bytes."""
    handshake_timeout: float = 10.0
    """Seconds a dialer waits for the carrier to open, and a server for a client to open one."""
    connections: int = 1024
    """Carriers a server holds at once, open or opening. It drops the first datagram of any more."""
    retry: bool = True
    """A server keeps no state for a client until a Retry proved its address. Costs a round trip per connection."""
    keepalive: float = 15.0
    """Seconds of silence after which this side pings. QUIC closes a connection quiet for its `idle_timeout`."""


class QuicLane(Lane):
    """One stream of a `Connection`."""

    def __init__(self, connection: Connection, ident: int, label: str) -> None:
        self.connection = connection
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
        return f"<QuicLane {self.ident} {self.label!r}>"

    def _check_send(self) -> None:
        if self._closed or self._eof_queued:
            raise anyio.ClosedResourceError
        if (failure := self._failure or self._stopped) is not None:
            raise anyio.BrokenResourceError from failure

    async def send(self, item: bytes) -> None:
        await anyio.lowlevel.checkpoint()
        view = memoryview(item)
        limit = self.connection.settings.send_buffer
        while view:
            self._check_send()
            room = limit - len(self._outbox)
            if room <= 0:
                await self._changed.wait()
                continue
            self._outbox += view[:room]
            view = view[room:]
            self.connection._ready(self)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        await anyio.lowlevel.checkpoint()
        while True:
            if self._closed:
                raise anyio.ClosedResourceError
            if self._inbox:
                data = bytes(self._inbox[:max_bytes])
                del self._inbox[:max_bytes]
                self.connection._consume(self.ident, len(data))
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
        self.connection._ready(self)

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        if self._closed:
            return
        self._closed = True
        if self._eof_queued and self._eof_received and self._failure is None and self._stopped is None:
            # A goodbye both ways: the writer sends what is queued and the EOF, then forgets the lane.
            if self._eof_sent:
                self.connection._forget(self)
        else:
            self.connection._abandon(self)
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


class Connection:
    """One QUIC connection and its lanes. A subclass gives the streams their meaning."""

    SETTINGS: ClassVar[type[Settings]] = Settings
    CANCEL: ClassVar[int]
    """The error code that resets a lane and stops its reading when a side gives it up."""
    WEBTRANSPORT: ClassVar[bool] = False

    def __init__(
        self,
        quic: QuicConnection,
        send: Send,
        settings: Settings,
        server: Server | None = None,
    ) -> None:
        self.settings = settings
        self.refused = 0
        """Lanes the peer opened that this side refused."""
        self._quic = quic
        self._h3 = H3Connection(quic, enable_webtransport=self.WEBTRANSPORT)
        self._send = send
        self._server = server
        self._client = quic.configuration.is_client
        self._cids: set[bytes] = set()
        """The connection ids the server routes to this connection."""
        self._opened = anyio.Event()
        """The carrier is open, or the connection failed first."""
        self._born = anyio.current_time()
        self._lanes: dict[int, QuicLane] = {}
        self._written: set[int] = set()
        """Streams given data or their end that the peer may not have acknowledged yet."""
        self._sending: deque[QuicLane] = deque()
        self._outgoing = Signal()
        self._idle = False
        """The writer sent everything QUIC would send. Only `_wake` and the writer change it."""
        self._flushed = Signal()
        self._writing = True
        self._transmitting = anyio.Lock()
        self._last_sent = anyio.current_time()
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[QuicLane](settings.pending_opens)
        self._failure: BaseException | None = None

    @classmethod
    def configured(cls, configuration: QuicConfiguration, settings: Settings, *, is_client: bool) -> QuicConfiguration:
        """*configuration*, which holds the TLS side, with what this kind of carrier needs of QUIC and HTTP/3."""
        return dataclasses.replace(
            configuration,
            is_client=is_client,
            alpn_protocols=H3_ALPN,
            manual_stream_flow_control=True,
            max_stream_data=settings.window,
        )

    @property
    def failure(self) -> BaseException | None:
        """Why the carrier stopped: the connection closed, failed, or timed out."""
        return self._failure

    async def accept(self) -> QuicLane:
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

    def _ready(self, lane: QuicLane) -> None:
        if lane not in self._sending:
            self._sending.append(lane)
        self._wake()

    def _consume(self, ident: int, amount: int) -> None:
        if self._failure is None:
            self._quic.consume_stream_data(ident, amount)
            self._wake()

    def _forget(self, lane: QuicLane) -> None:
        if self._lanes.get(lane.ident) is lane:
            del self._lanes[lane.ident]
        with contextlib.suppress(ValueError):
            self._sending.remove(lane)

    def _abandon(self, lane: QuicLane) -> None:
        """End both ways of a lane its holder closed early. Both calls do nothing on a stream QUIC finished."""
        self._forget(lane)
        if self._failure is None:
            self._end_stream(lane.ident, self.CANCEL)

    def _end_stream(self, ident: int, code: int) -> None:
        if self._quic.can_send_stream_data(ident):
            self._quic.reset_stream(ident, code)
        self._quic.stop_stream(ident, code)
        self._wake()

    # What a subclass says.

    def _deadline(self) -> float:
        """When the connection next has timed work: the writer calls `_expire` then. A subclass adds its own."""
        if self._server is not None and not self._opened.is_set():
            return self._born + self.settings.handshake_timeout
        return math.inf

    def _expire(self, now: float) -> None:
        if Connection._deadline(self) <= now:
            # A half-open connection would hold its place at the server until QUIC's idle timeout.
            self._quic.close(error_code=ErrorCode.H3_NO_ERROR, reason_phrase="the carrier did not open in time")
            self._fail(anyio.BrokenResourceError("the carrier did not open in time"))

    async def _start(self, authority: str, headers: Headers) -> None:
        """Open the carrier on a dialer's connection, whose handshake has begun. Its requests carry *headers*."""
        raise NotImplementedError

    def _http_event(self, event: H3Event) -> None:
        raise NotImplementedError

    def _send_chunk(self, lane: QuicLane, chunk: bytes) -> None:
        raise NotImplementedError

    def _send_end(self, lane: QuicLane) -> None:
        raise NotImplementedError

    def _reset(self, ident: int, code: int) -> None:
        """The peer reset *ident*."""
        if (lane := self._lanes.get(ident)) is not None:
            self._forget(lane)
            lane._break(anyio.BrokenResourceError("the peer reset lane %d: %#x" % (ident, code)), discard=True)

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
        # HTTP/3 reports no reset of a stream it does not parse, such as a WebTransport stream's: QUIC's own events do.
        match event:
            case StreamReset(stream_id=ident, error_code=code):
                self._reset(ident, code)
            case StopSendingReceived(stream_id=ident, error_code=code):
                if (lane := self._lanes.get(ident)) is not None:
                    with contextlib.suppress(ValueError):
                        self._sending.remove(lane)
                    lane._stop(anyio.BrokenResourceError("the peer stopped reading lane %d: %#x" % (ident, code)))
                    # A lane closed with a goodbye waits for the writer to send its EOF, which now never goes.
                    if lane._closed:
                        self._forget(lane)
            case ConnectionIdIssued(connection_id=cid):
                self._route(cid)
            case ConnectionIdRetired(connection_id=cid):
                self._unroute(cid)
            case ConnectionTerminated(error_code=code, reason_phrase=reason):
                self._fail(anyio.BrokenResourceError("the connection closed: %#x %s" % (code, reason)))
            case _:
                pass

    # The writer.

    def _serialize(self) -> None:
        """Give QUIC the lanes' queued bytes, a lane at a time, while it holds little of each unsent."""
        moved = 0
        blocked: list[QuicLane] = []
        while self._sending and moved < self.settings.batch:
            lane = self._sending.popleft()
            if lane._outbox:
                room = self.settings.backlog - self._quic.get_stream_send_backlog(lane.ident)
                if room <= 0:
                    blocked.append(lane)
                    continue
                chunk = bytes(lane._outbox[:room])
                del lane._outbox[:room]
                self._send_chunk(lane, chunk)
                self._written.add(lane.ident)
                moved += len(chunk)
                lane._changed.fire()
            if not lane._outbox and lane._eof_queued and not lane._eof_sent:
                self._send_end(lane)
                self._written.add(lane.ident)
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
            self._unacknowledged()
            if (deadline := self._deadline()) <= anyio.current_time():
                self._expire(anyio.current_time())
                continue
            timer = self._quic.get_timer()
            ping_at = self._last_sent + self.settings.keepalive
            wake_at = min(ping_at, deadline, math.inf if timer is None else timer)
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
        """Whether QUIC holds bytes of any lane unsent."""
        return any(self._quic.get_stream_send_backlog(ident) for ident in self._written)

    def _unacknowledged(self) -> bool:
        """Whether the peer has yet to acknowledge bytes of any lane. Forgets the streams it has acknowledged."""
        self._written = {ident for ident in self._written if not self._quic.is_stream_send_acknowledged(ident)}
        return bool(self._written)

    async def _drain(self) -> None:
        self._wake()
        while self._writing and self._failure is None and (self._sending or not self._idle or self._unsent()):
            await self._flushed.wait()

    async def _delivered(self) -> None:
        """Wait until the peer acknowledged every lane's bytes. Each datagram that arrives runs the writer once."""
        await self._drain()
        while self._writing and self._failure is None and self._unacknowledged():
            await self._flushed.wait()

    async def _finish(self, abandoned: bool) -> None:
        """Deliver what is queued, unless the block was left by an error, then close the connection.

        The wait is for the peer's acknowledgements, not for one send:
        CONNECTION_CLOSE ends retransmission, so a loss just before it would
        lose a lane's last bytes.
        """
        with anyio.CancelScope(shield=True):
            if self._failure is None and not abandoned:
                with anyio.move_on_after(self.settings.linger):
                    await self._delivered()
            if self._failure is None:
                self._quic.close(error_code=ErrorCode.H3_NO_ERROR)
                with contextlib.suppress(*LINK_ERRORS), anyio.move_on_after(self.settings.linger):
                    await self._transmit()
            self._fail(anyio.ClosedResourceError("the carrier closed"))

    @asynccontextmanager
    async def _held(self) -> AsyncIterator[Connection]:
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
        self._sending.clear()
        self._accept_send.close()
        for cid in list(self._cids):
            self._unroute(cid)
        if self._server is not None:
            self._server._connections.discard(self)
        self._opened.set()
        self._outgoing.fire()
        self._flushed.fire()


@asynccontextmanager
async def dialing[C: Connection](
    kind: type[C],
    host: str,
    port: int,
    configuration: QuicConfiguration,
    settings: Settings | None = None,
    authority: str | None = None,
    headers: Headers = (),
) -> AsyncIterator[C]:
    """A carrier of *kind* to *host*, for the life of the block.

    *configuration* holds the TLS side: `server_name`, and `cadata` or
    `verify_mode`. *authority* is the HTTP authority, *host* by default.
    Every request the carrier sends carries *headers*.
    """
    settings = settings or kind.SETTINGS()
    quic = QuicConnection(configuration=kind.configured(configuration, settings, is_client=True))
    refused: Exception | None = None
    async with await anyio.create_connected_udp_socket(host, port) as socket, anyio.create_task_group() as tasks:
        addr = socket.extra(anyio.abc.SocketAttribute.remote_address)

        async def send(data: bytes, _addr: NetworkAddress) -> None:
            await socket.send(data)

        connection = kind(quic, send, settings)
        quic.connect(addr, now=anyio.current_time())
        tasks.start_soon(connection._write)
        tasks.start_soon(_read, socket, addr, connection)
        try:
            with anyio.fail_after(settings.handshake_timeout):
                await connection._start(authority or host, headers)
        except (anyio.BrokenResourceError, TimeoutError) as exc:
            # Raised outside the task group, which would wrap it in a group of its own.
            refused = exc
            await connection._finish(abandoned=True)
            tasks.cancel_scope.cancel()
        except BaseException:
            # A cancelled dial still tells the server, which would otherwise wait out its idle timeout.
            await connection._finish(abandoned=True)
            raise
        else:
            try:
                async with connection._held():
                    yield connection
            finally:
                tasks.cancel_scope.cancel()
    if refused is not None:
        raise refused


async def _read(socket: anyio.abc.ConnectedUDPSocket, addr: NetworkAddress, connection: Connection) -> None:
    try:
        async for data in socket:
            connection._datagram(data, addr)
    except LINK_ERRORS as exc:
        connection._fail(exc)


class Server[C: Connection]:
    """Carriers of one kind that clients open on one UDP socket. A subclass names the kind."""

    connection: ClassVar[type[Connection]]

    def __init__(
        self,
        socket: anyio.abc.UDPSocket,
        configuration: QuicConfiguration,
        settings: Settings,
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        self.settings = settings
        self.refused = 0
        """Carriers refused for want of room."""
        self.dropped = 0
        """First datagrams dropped at the connection limit. A client sends its first again, and each one counts."""
        self._connections: set[Connection] = set()
        self._socket = socket
        self._configuration = self.connection.configured(configuration, settings, is_client=False)
        self._tasks = tasks
        self._routes: dict[bytes, Connection] = {}
        """Each connection by every connection id it answers to."""
        self._sending = anyio.Lock()
        self._retry = QuicRetryTokenHandler() if settings.retry else None
        self._arrivals_send, self._arrivals_receive = anyio.create_memory_object_stream[C](settings.pending_opens)

    @classmethod
    @asynccontextmanager
    async def serving[S: Server](
        cls: type[S],
        socket: anyio.abc.UDPSocket,
        configuration: QuicConfiguration,
        settings: Settings | None = None,
    ) -> AsyncIterator[S]:
        """Take carriers on *socket* for the life of the block. *configuration* holds the certificate and its key."""
        async with anyio.create_task_group() as tasks:
            server = cls(socket, configuration, settings or cls.connection.SETTINGS(), tasks)
            tasks.start_soon(server._receive)
            try:
                yield server
            finally:
                with anyio.CancelScope(shield=True):
                    server._arrivals_send.close()
                    for connection in set(server._connections):
                        await connection.abort()
                    tasks.cancel_scope.cancel()
                    await socket.aclose()

    async def accept(self) -> AbstractAsyncContextManager[C]:
        """The next carrier, whose block closes it."""
        try:
            connection = await self._arrivals_receive.receive()
        except anyio.EndOfStream:
            raise anyio.BrokenResourceError("the server closed") from None
        return connection._held()

    def _arrived(self, connection: C) -> bool:
        try:
            self._arrivals_send.send_nowait(connection)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self.refused += 1
            return False
        return True

    async def _send(self, data: bytes, addr: NetworkAddress) -> None:
        async with self._sending:
            await self._socket.sendto(data, *addr[:2])

    async def _receive(self) -> None:
        async for data, addr in self._socket:
            if (reply := self._datagram(data, addr)) is not None:
                # An address that refuses a reply must not end the server.
                with contextlib.suppress(OSError):
                    await self._send(reply, addr)

    def _datagram(self, data: bytes, addr: NetworkAddress) -> bytes | None:
        """Hand a datagram to its connection, by its destination connection id, or start one for a client's first.

        What the server answers without a connection: a Retry, or the versions it speaks.
        """
        try:
            header = pull_quic_header(Buffer(data=data), host_cid_length=self._configuration.connection_id_length)
        except ValueError:
            return None
        versions = self._configuration.supported_versions
        # A Version Negotiation packet has version 0: answering one would let two spoofed servers loop.
        if (
            header.packet_type != QuicPacketType.VERSION_NEGOTIATION
            and header.version is not None
            and header.version not in versions
        ):
            return encode_quic_version_negotiation(
                source_cid=header.destination_cid, destination_cid=header.source_cid, supported_versions=versions
            )
        connection = self._routes.get(header.destination_cid)
        if connection is None:
            if header.packet_type != QuicPacketType.INITIAL or len(data) < SMALLEST_MAX_DATAGRAM_SIZE:
                return None
            original = header.destination_cid
            retry_source: bytes | None = None
            if self._retry is not None:
                if not header.token:
                    source = os.urandom(8)
                    return encode_quic_retry(
                        version=header.version,
                        source_cid=source,
                        destination_cid=header.source_cid,
                        original_destination_cid=header.destination_cid,
                        retry_token=self._retry.create_token(
                            address=addr,
                            original_destination_connection_id=header.destination_cid,
                            retry_source_connection_id=source,
                            now=anyio.current_time(),
                        ),
                    )
                try:
                    original = self._retry.validate_token(
                        address=addr,
                        destination_cid=header.destination_cid,
                        token=header.token,
                        now=anyio.current_time(),
                    )
                except ValueError:
                    # RFC 9000 section 8.1.3 lets a server drop it: the client's dial times out.
                    return None
                retry_source = header.destination_cid
            if len(self._connections) >= self.settings.connections:
                self.dropped += 1
                return None
            quic = QuicConnection(
                configuration=self._configuration,
                original_destination_connection_id=original,
                retry_source_connection_id=retry_source,
            )
            connection = self.connection(quic, self._send, self.settings, self)
            self._connections.add(connection)
            connection._route(header.destination_cid)
            connection._route(quic.host_cid)
            self._tasks.start_soon(connection._write)
        connection._datagram(data, addr)
        return None
