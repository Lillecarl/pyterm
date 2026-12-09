"""An edge node: a carrier arrives as one kind of stream and leaves as another.

A tunnel call and a WebSocket carry the same gRPC messages, so an edge moves
each whole message across without reading the mux inside. Each send is one
whole message, however its bytes arrived, so a WebSocket on either side gets
one binary message per gRPC message.

An edge so puts a carrier behind whichever load balancer the next hop has:
browsers dial WebSockets, and the edge carries them on as tunnel calls
through a gRPC balancer, or the other way round.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from typing import Final

import anyio
import anyio.abc
from anyio.streams.buffered import BufferedByteReceiveStream

from pywire.framing import FramingError, frame, read_message
from pywire.mux import LINK_ERRORS
from pywire.tunnel import MAX_MESSAGE, MessageServer

OPEN_WAIT: Final = 10.0
"""How long a carrier waits for its upstream stream to open before the edge closes it."""

LINGER: Final = 5.0
"""How long the other direction may run on after one side ends cleanly, to carry the peer's goodbye."""

CARRIER_ENDS: Final = (*LINK_ERRORS, anyio.IncompleteRead, FramingError)
"""What ends one carrier and no other."""

Opener = Callable[[], Awaitable[anyio.abc.ByteStream]]
"""Opens one upstream stream of gRPC messages: a tunnel call, or a WebSocket."""


async def _pump(source: anyio.abc.ByteStream, sink: anyio.abc.ByteStream) -> None:
    """Move whole messages from *source* to *sink*, and pass a clean end on as an EOF."""
    reader = BufferedByteReceiveStream(source)
    while True:
        try:
            message = await read_message(reader, MAX_MESSAGE)
        except anyio.EndOfStream:
            await sink.send_eof()
            return
        await sink.send(frame(message))


async def _close(stream: anyio.abc.ByteStream) -> None:
    with anyio.CancelScope(shield=True), contextlib.suppress(*LINK_ERRORS):
        await stream.aclose()


async def bridge(down: anyio.abc.ByteStream, up: anyio.abc.ByteStream) -> None:
    """Carry gRPC messages both ways until both sides end, or one breaks; then close both."""
    try:
        async with anyio.create_task_group() as tasks:

            async def run(source: anyio.abc.ByteStream, sink: anyio.abc.ByteStream) -> None:
                try:
                    await _pump(source, sink)
                except CARRIER_ENDS:
                    tasks.cancel_scope.cancel()
                else:
                    tasks.cancel_scope.deadline = min(tasks.cancel_scope.deadline, anyio.current_time() + LINGER)

            tasks.start_soon(run, down, up)
            tasks.start_soon(run, up, down)
    finally:
        await _close(down)
        await _close(up)


async def _carry(down: anyio.abc.ByteStream, open_upstream: Opener) -> None:
    try:
        with anyio.fail_after(OPEN_WAIT):
            up = await open_upstream()
    except CARRIER_ENDS:
        # TimeoutError is an OSError, so a slow upstream lands here too.
        await _close(down)
        return
    except BaseException:
        await _close(down)
        raise
    await bridge(down, up)


async def serve(server: MessageServer, open_upstream: Opener) -> None:
    """Carry each carrier *server* takes on in a stream *open_upstream* opens.

    Returns once the server has closed and the last carrier has ended. A carrier
    whose upstream fails to open is closed, and the edge goes on.
    """
    async with anyio.create_task_group() as tasks:
        while True:
            try:
                down = await server.accept_stream()
            except anyio.BrokenResourceError:
                return
            tasks.start_soon(_carry, down, open_upstream)
