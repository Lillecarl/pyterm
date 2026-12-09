"""A carrier with a connection per lane: for a transport whose connections are cheap and independent.

Each side listens, and opens a lane by connecting to the other's listener. An
SSH channel to a Unix socket arrives as such a connection, with no name, so a
lane's first message is a `Greeting` that carries its label.

There is no link to lose: each lane ends on its own, and `accept` waits for
connections until the carrier closes. A peer's liveness is the session's job.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import anyio.abc
import anyio.lowlevel
import msgspec
from anyio.streams.buffered import BufferedByteStream

from pywire.carrier import Lane
from pywire.framing import FramingError, frame, read_message


class Greeting(msgspec.Struct, frozen=True):
    label: str


@dataclass(frozen=True, slots=True)
class Settings:
    pending_opens: int = 64
    """Lanes the peer opened that wait for `accept`. More are closed at once."""
    greeting_timeout: float = 10.0
    """Seconds a new connection has to name its lane."""
    greeting_limit: int = 4096
    """Bytes a greeting may take."""


class SocketLane(Lane):
    def __init__(self, carrier: Sockets, stream: BufferedByteStream, label: str) -> None:
        self._carrier = carrier
        self._stream = stream
        self.label = label
        carrier._lanes.add(self)

    def __repr__(self) -> str:
        return f"<SocketLane {self.label!r}>"

    @property
    def extra_attributes(self) -> Mapping[Any, Callable[[], Any]]:  # Any: anyio's own signature
        return self._stream.extra_attributes

    async def send(self, item: bytes) -> None:
        await self._stream.send(item)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        return await self._stream.receive(max_bytes)

    async def send_eof(self) -> None:
        await self._stream.send_eof()

    async def aclose(self) -> None:
        self._carrier._lanes.discard(self)
        await self._stream.aclose()


class Sockets:
    """Lanes as connections. Make one with `Sockets.serving`."""

    def __init__(self, peer: anyio.abc.ByteStreamConnectable, settings: Settings) -> None:
        self.settings = settings
        self.refused = 0
        """Connections closed for want of room, or for a bad greeting."""
        self._peer = peer
        self._lanes: set[SocketLane] = set()
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[SocketLane](settings.pending_opens)

    @classmethod
    @asynccontextmanager
    async def serving(
        cls,
        listener: anyio.abc.Listener[anyio.abc.ByteStream],
        peer: anyio.abc.ByteStreamConnectable,
        settings: Settings | None = None,
    ) -> AsyncIterator[Sockets]:
        """Accept lanes on *listener* and open them through *peer*, for the life of the block."""
        carrier = cls(peer, settings or Settings())
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(carrier._listen, listener, tasks)
            try:
                yield carrier
            finally:
                tasks.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await listener.aclose()
                    await carrier.close()

    async def close(self) -> None:
        """Stop accepting, and close every lane this carrier holds."""
        self._accept_send.close()
        for lane in list(self._lanes):
            await lane.aclose()

    async def open(self, label: str) -> SocketLane:
        stream = BufferedByteStream(await self._peer.connect())
        try:
            await stream.send(frame(msgspec.msgpack.encode(Greeting(label))))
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

    async def _listen(self, listener: anyio.abc.Listener[anyio.abc.ByteStream], tasks: anyio.abc.TaskGroup) -> None:
        # Not `listener.serve`: it hands each connection to a task that owns
        # and closes it, and a lane outlives the greeting.
        while True:
            tasks.start_soon(self._greet, await listener.accept())

    async def _greet(self, raw: anyio.abc.ByteStream) -> None:
        stream = BufferedByteStream(raw)
        lane: SocketLane | None = None
        with anyio.move_on_after(self.settings.greeting_timeout):
            with contextlib.suppress(anyio.EndOfStream, anyio.IncompleteRead, FramingError, msgspec.DecodeError):
                message = await read_message(stream, self.settings.greeting_limit)
                lane = SocketLane(self, stream, msgspec.msgpack.decode(message, type=Greeting).label)
        if lane is not None:
            with contextlib.suppress(anyio.WouldBlock, anyio.ClosedResourceError):
                self._accept_send.send_nowait(lane)
                return
            self._lanes.discard(lane)
        self.refused += 1
        with anyio.CancelScope(shield=True):
            await stream.aclose()
