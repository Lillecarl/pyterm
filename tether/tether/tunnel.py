"""A carrier in one gRPC call, for a link that passes calls one at a time.

A gRPC load balancer routes each call on its own, to any backend, so the
lanes of one mux do not stay together behind it: nginx gives each call a
backend connection of its own. A tunnel keeps a carrier in one call to
`TUNNEL`, with a mux inside it whose bytes travel as gRPC messages. The
balancer sees one long bidirectional call, and the session's heartbeat keeps
it from going idle.

nginx still needs `client_max_body_size 0`, which is 1 MiB per call by
default. Its read, send and body timeouts reset a call quiet for 60 s by
default, well over the session's 5 s heartbeat; a heartbeat over them costs
a redial each time (`test_the_heartbeat_keeps_a_carrier_through_nginx_open`).
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Final

import anyio
import anyio.abc
import anyio.lowlevel
from anyio.streams.buffered import BufferedByteReceiveStream

from tether.framing import read_message
from tether.mux import LINK_ERRORS, Mux, Settings, Side
from tether.wire import FramingError, Headers, frame

TUNNEL: Final = "tether.Mux/Tunnel"
"""The label, and so the gRPC method, of a tunnel call."""

MAX_MESSAGE: Final = 4 * 1024 * 1024
"""The largest message a tunnel reads: gRPC's usual receive limit. A mux writes far smaller ones."""

OUTER: Final = Settings(spares=0)
"""The mux that carries tunnel calls. Only the dialer opens them, so it needs no spares."""


class Messages(anyio.abc.ByteStream):
    """A stream's bytes as gRPC messages: each send is one message, in one send of *stream*."""

    def __init__(self, stream: anyio.abc.ByteStream) -> None:
        self.stream = stream
        self._reader = BufferedByteReceiveStream(stream)
        self._pending = b""

    async def send(self, item: bytes) -> None:
        await self.stream.send(frame(item))

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if not self._pending:
            try:
                self._pending = await read_message(self._reader, MAX_MESSAGE)
            except (anyio.IncompleteRead, FramingError) as exc:
                raise anyio.BrokenResourceError("the tunnel carried something that is not a message") from exc
        else:
            await anyio.lowlevel.checkpoint()
        data, self._pending = self._pending[:max_bytes], self._pending[max_bytes:]
        return data

    async def send_eof(self) -> None:
        await self.stream.send_eof()

    async def aclose(self) -> None:
        await self.stream.aclose()


@asynccontextmanager
async def dialing(
    link: anyio.abc.ByteStream, settings: Settings | None = None, headers: Headers = ()
) -> AsyncIterator[Mux]:
    """A carrier in one tunnel call over *link*, for the life of the block. The call carries *headers*."""
    async with (
        Mux.over(link, Side.DIALER, OUTER, headers) as outer,
        inside(await outer.open(TUNNEL), settings) as inner,
    ):
        yield inner


def inside(call: anyio.abc.ByteStream, settings: Settings | None = None) -> AbstractAsyncContextManager[Mux]:
    """The dialer's carrier in *call*, a tunnel call that some carrier opened, for the life of the block."""
    return Mux.over(Messages(call), Side.DIALER, settings)


class MessageServer:
    """The listener's side of carriers whose mux travels as gRPC messages on some stream: a subclass finds the streams."""

    def __init__(self, settings: Settings | None) -> None:
        self.settings = settings
        self.refused = 0
        """Streams closed because they were not carriers, or because no one took them in time."""
        self._arrivals_send, self._arrivals_receive = anyio.create_memory_object_stream[anyio.abc.ByteStream](
            (settings or Settings()).pending_opens
        )

    @classmethod
    @asynccontextmanager
    async def serving[S: MessageServer](
        cls: type[S], listener: anyio.abc.Listener[anyio.abc.ByteStream], settings: Settings | None = None
    ) -> AsyncIterator[S]:
        """Take connections on *listener* for the life of the block. *settings* are the carriers' muxes'."""
        server = cls(settings)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server._listen, listener, tasks)
            try:
                yield server
            finally:
                tasks.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await listener.aclose()
                    server._arrivals_send.close()
                    async for unclaimed in server._arrivals_receive:
                        await unclaimed.aclose()

    async def accept(self) -> AbstractAsyncContextManager[Mux]:
        """The next carrier that arrived, whose block closes it."""
        return Mux.over(Messages(await self.accept_stream()), Side.LISTENER, self.settings)

    async def accept_stream(self) -> anyio.abc.ByteStream:
        """The next carrier that arrived, as the stream of gRPC messages it is. The caller closes it."""
        try:
            return await self._arrivals_receive.receive()
        except anyio.EndOfStream:
            raise anyio.BrokenResourceError("the server closed") from None

    async def _listen(self, listener: anyio.abc.Listener[anyio.abc.ByteStream], tasks: anyio.abc.TaskGroup) -> None:
        try:
            while True:
                tasks.start_soon(self._serve_link, await listener.accept())
        except anyio.ClosedResourceError, anyio.BrokenResourceError:
            self._arrivals_send.close()

    async def _serve_link(self, link: anyio.abc.ByteStream) -> None:
        raise NotImplementedError

    async def _offer(self, stream: anyio.abc.ByteStream) -> None:
        """Queue *stream* for `accept`, or close it if the queue is full or gone."""
        try:
            self._arrivals_send.send_nowait(stream)
        except anyio.WouldBlock, anyio.ClosedResourceError:
            self.refused += 1
            await stream.aclose()


class TunnelServer(MessageServer):
    """Each tunnel call, on whichever connection it arrives, is a carrier."""

    async def _serve_link(self, link: anyio.abc.ByteStream) -> None:
        # The outer mux lives as long as its link: a tunnel taken from it is a carrier until then.
        with contextlib.suppress(*LINK_ERRORS):
            async with Mux.over(link, Side.LISTENER, OUTER) as outer:
                while True:
                    call = await outer.accept()
                    if call.label == TUNNEL:
                        await self._offer(call)
                    else:
                        self.refused += 1
                        await call.aclose()
