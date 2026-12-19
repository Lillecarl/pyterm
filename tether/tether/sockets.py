"""A carrier with a connection per lane: for a transport whose connections are cheap and independent.

Each side listens, and opens a lane by connecting to the other's listener. An
SSH channel to a Unix socket arrives as such a connection, with no name, so a
connection's first message says what it is.

A dialer starts a carrier with `Announce`, on a connection it keeps open: that
connection is the carrier's link, and either side closes the carrier when it
ends. `Announce` names the dialer's own listener, where the listener opens
lanes back, so one `SocketsServer` serves any number of dialers. Every other
connection starts with a `Greeting` that names its carrier and its label.

The listener resolves that name through its `Backs`. `BackDirectory` is the
one to use when a dialer is anybody but the listener itself: a name reaches
only a socket in one directory, and the file goes when its carrier closes.
"""

from __future__ import annotations

import contextlib
import secrets
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import anyio
import anyio.abc
import anyio.lowlevel
import msgspec
from anyio.streams.buffered import BufferedByteStream

from tether.carrier import Lane
from tether.framing import read_message
from tether.wire import FramingError, frame


class Announce(msgspec.Struct, frozen=True, tag="announce"):
    carrier: str
    back: str
    """Where the listener connects to open a lane. Its `Backs` decide what that may reach."""


class Welcome(msgspec.Struct, frozen=True, tag="welcome"):
    pass


class Greeting(msgspec.Struct, frozen=True, tag="greeting"):
    carrier: str
    label: str


_first = msgspec.msgpack.Decoder(Announce | Greeting)
_LINK_ERRORS = (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError)


@dataclass(frozen=True, slots=True)
class Settings:
    pending_opens: int = 64
    """Lanes the peer opened that wait for `accept`, and carriers that wait at a server. More are closed at once."""
    greeting_timeout: float = 10.0
    """Seconds a new connection has to say what it is, and a dialer waits for its `Welcome`."""
    greeting_limit: int = 4096
    """Bytes a greeting may take."""


class Backs(Protocol):
    """How a listener reaches the back socket a dialer announced."""

    def connectable(self, back: str) -> anyio.abc.ByteStreamConnectable:
        """Where lanes for *back* go. Raise `ValueError` to refuse the dialer."""
        ...

    async def release(self, back: str) -> None:
        """The carrier that announced *back* closed."""
        ...


@dataclass(frozen=True, slots=True)
class BackDirectory:
    """A back socket is a name in *path*, a directory the listener owns that holds nothing else.

    Each file goes when its carrier closes. A dialer over SSH needs that:
    OpenSSH leaves the file of a forward behind, one per redial.
    """

    path: str

    def connectable(self, back: str) -> anyio.abc.ByteStreamConnectable:
        if not back or back in {".", ".."} or "/" in back or "\0" in back:
            raise ValueError("a back socket is a name in %s, not %r" % (self.path, back))
        return anyio.UNIXConnectable(f"{self.path}/{back}")

    async def release(self, back: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            await anyio.Path(self.path, back).unlink()


@dataclass(frozen=True, slots=True)
class AnyPath:
    """A back socket is any Unix path the dialer names, and stays when its carrier closes.

    Only for a dialer that the listener trusts as itself: the listener
    connects wherever the dialer says.
    """

    def connectable(self, back: str) -> anyio.abc.ByteStreamConnectable:
        return anyio.UNIXConnectable(back)

    async def release(self, back: str) -> None:
        await anyio.lowlevel.checkpoint()


class SocketLane(Lane):
    def __init__(self, carrier: Sockets, stream: BufferedByteStream, label: str) -> None:
        self._carrier = carrier
        self._stream = stream
        self.label = label
        self._dropped = False
        """The carrier closed this lane, not its holder."""
        carrier._lanes.add(self)

    def __repr__(self) -> str:
        return f"<SocketLane {self.label!r}>"

    @property
    def extra_attributes(self) -> Mapping[Any, Callable[[], Any]]:  # Any: anyio's own signature
        return self._stream.extra_attributes

    async def send(self, item: bytes) -> None:
        with self._translated():
            await self._stream.send(item)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        with self._translated():
            return await self._stream.receive(max_bytes)

    async def send_eof(self) -> None:
        with self._translated():
            await self._stream.send_eof()

    @contextlib.contextmanager
    def _translated(self) -> Iterator[None]:
        try:
            yield
        except anyio.ClosedResourceError:
            if self._dropped:
                raise anyio.BrokenResourceError("the carrier closed") from None
            raise

    async def aclose(self) -> None:
        self._carrier._lanes.discard(self)
        await self._stream.aclose()


class Sockets:
    """One carrier's lanes, as connections. Dial one with `Sockets.dialing`; a `SocketsServer` accepts them."""

    def __init__(
        self,
        ident: str,
        peer: anyio.abc.ByteStreamConnectable,
        link: BufferedByteStream,
        settings: Settings,
        server: SocketsServer | None = None,
    ) -> None:
        self.ident = ident
        self.settings = settings
        self.refused = 0
        """Connections closed for want of room, or for a bad greeting."""
        self._peer = peer
        self._link = link
        self._server = server
        self._closed = False
        self._lanes: set[SocketLane] = set()
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[SocketLane](settings.pending_opens)

    @classmethod
    @asynccontextmanager
    async def dialing(
        cls,
        listener: anyio.abc.Listener[anyio.abc.ByteStream],
        peer: anyio.abc.ByteStreamConnectable,
        back: str,
        settings: Settings | None = None,
    ) -> AsyncIterator[Sockets]:
        """Announce a carrier at *peer*, whose lanes come back to *listener* at *back*, for the life of the block."""
        settings = settings or Settings()
        ident = secrets.token_hex(16)
        link: BufferedByteStream | None = None
        try:
            link = BufferedByteStream(await peer.connect())
            with anyio.fail_after(settings.greeting_timeout):
                await link.send(frame(msgspec.msgpack.encode(Announce(ident, back))))
                msgspec.msgpack.decode(await read_message(link, settings.greeting_limit), type=Welcome)
        except BaseException:
            with anyio.CancelScope(shield=True):
                if link is not None:
                    await link.aclose()
                await listener.aclose()
            raise
        carrier = cls(ident, peer, link, settings)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(carrier._watch_link)
            tasks.start_soon(carrier._listen, listener, tasks)
            try:
                yield carrier
            finally:
                tasks.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await listener.aclose()
                    await carrier.close()

    async def __aenter__(self) -> Sockets:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        with anyio.CancelScope(shield=True):
            await self.close()

    async def close(self) -> None:
        """Stop accepting, close every lane, and drop the link, which closes the peer's side too."""
        self._closed = True
        if self._server is not None:
            with anyio.CancelScope(shield=True):
                await self._server._release(self.ident)
        self._accept_send.close()
        with contextlib.suppress(*_LINK_ERRORS):
            await self._link.aclose()
        for lane in list(self._lanes):
            lane._dropped = True
            await lane.aclose()

    async def open(self, label: str) -> SocketLane:
        if self._closed:
            raise anyio.BrokenResourceError("the carrier closed")
        stream = BufferedByteStream(await self._peer.connect())
        try:
            await stream.send(frame(msgspec.msgpack.encode(Greeting(self.ident, label))))
        except BaseException:
            with anyio.CancelScope(shield=True):
                await stream.aclose()
            raise
        return SocketLane(self, stream, label)

    async def accept(self) -> SocketLane:
        try:
            return await self._accept_receive.receive()
        except anyio.EndOfStream:
            raise anyio.BrokenResourceError("the carrier closed") from None

    async def _watch_link(self) -> None:
        # The peer sends nothing after the welcome: a byte, the end or a failure all close the carrier.
        with contextlib.suppress(*_LINK_ERRORS):
            await self._link.receive()
        await self.close()

    def _offer(self, stream: BufferedByteStream, label: str) -> bool:
        lane = SocketLane(self, stream, label)
        try:
            self._accept_send.send_nowait(lane)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self._lanes.discard(lane)
            return False
        return True

    async def _listen(self, listener: anyio.abc.Listener[anyio.abc.ByteStream], tasks: anyio.abc.TaskGroup) -> None:
        # Not `listener.serve`: it hands each connection to a task that owns
        # and closes it, and a lane outlives the greeting.
        while True:
            tasks.start_soon(self._greet, await listener.accept())

    async def _greet(self, raw: anyio.abc.ByteStream) -> None:
        stream = BufferedByteStream(raw)
        first = await _read_first(stream, self.settings)
        if isinstance(first, Greeting) and first.carrier == self.ident and self._offer(stream, first.label):
            return
        self.refused += 1
        with anyio.CancelScope(shield=True):
            await stream.aclose()


class SocketsServer:
    """The listener's side: each dialer's `Announce` starts a carrier, and its lanes find it by name."""

    def __init__(self, backs: Backs, settings: Settings) -> None:
        self.settings = settings
        self.refused = 0
        """Connections closed for want of room, because they named no live carrier, or a back `backs` refused."""
        self.carriers: dict[str, Sockets] = {}
        """Every carrier whose link is up, by name."""
        self._backs = backs
        self._back_of: dict[str, str] = {}
        """The back each carrier announced, until `backs` released it."""
        self._arrivals_send, self._arrivals_receive = anyio.create_memory_object_stream[Sockets](settings.pending_opens)

    @classmethod
    @asynccontextmanager
    async def serving(
        cls,
        listener: anyio.abc.Listener[anyio.abc.ByteStream],
        backs: Backs,
        settings: Settings | None = None,
    ) -> AsyncIterator[SocketsServer]:
        """Take carriers on *listener*, and reach each dialer's back socket through *backs*, for the life of the block."""
        server = cls(backs, settings or Settings())
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server._listen, listener, tasks)
            try:
                yield server
            finally:
                tasks.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await listener.aclose()
                    server._arrivals_send.close()
                    for carrier in list(server.carriers.values()):
                        await carrier.close()

    async def accept(self) -> Sockets:
        """The next carrier a dialer announced. Its block, or `close`, closes it."""
        try:
            return await self._arrivals_receive.receive()
        except anyio.EndOfStream:
            raise anyio.BrokenResourceError("the server closed") from None

    async def _listen(self, listener: anyio.abc.Listener[anyio.abc.ByteStream], tasks: anyio.abc.TaskGroup) -> None:
        while True:
            tasks.start_soon(self._arrive, await listener.accept())

    async def _arrive(self, raw: anyio.abc.ByteStream) -> None:
        stream = BufferedByteStream(raw)
        first = await _read_first(stream, self.settings)
        if isinstance(first, Announce):
            peer = self._back_for(first)
            if peer is not None:
                carrier = Sockets(first.carrier, peer, stream, self.settings, self)
                self.carriers[carrier.ident] = carrier
                self._back_of[carrier.ident] = first.back
                try:
                    self._arrivals_send.send_nowait(carrier)
                except anyio.WouldBlock, anyio.ClosedResourceError:
                    self.refused += 1
                    await carrier.close()
                    return
                with contextlib.suppress(*_LINK_ERRORS):
                    await stream.send(frame(msgspec.msgpack.encode(Welcome())))
                await carrier._watch_link()
                return
        elif isinstance(first, Greeting):
            carrier = self.carriers.get(first.carrier)
            if carrier is not None and carrier._offer(stream, first.label):
                return
        self.refused += 1
        with anyio.CancelScope(shield=True):
            await stream.aclose()

    def _back_for(self, announce: Announce) -> anyio.abc.ByteStreamConnectable | None:
        # A back another carrier holds would be released, and its file removed, when this one closes.
        if announce.carrier in self.carriers or announce.back in self._back_of.values():
            return None
        try:
            return self._backs.connectable(announce.back)
        except ValueError:
            return None

    async def _release(self, ident: str) -> None:
        self.carriers.pop(ident, None)
        back = self._back_of.pop(ident, None)
        if back is not None:
            await self._backs.release(back)


async def _read_first(stream: BufferedByteStream, settings: Settings) -> Announce | Greeting | None:
    """What a new connection says it is, or None if it says nothing valid in time."""
    with anyio.move_on_after(settings.greeting_timeout):
        with contextlib.suppress(anyio.EndOfStream, anyio.IncompleteRead, FramingError, msgspec.DecodeError):
            return _first.decode(await read_message(stream, settings.greeting_limit))
    return None
