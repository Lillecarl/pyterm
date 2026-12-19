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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final

import anyio
import anyio.abc
from anyio.streams.buffered import BufferedByteReceiveStream

from tether.framing import read_message
from tether.mux import LINK_ERRORS, SESSION_HEADER, Mux, RequestAttribute, Side
from tether.signal import Signal
from tether.tunnel import MAX_MESSAGE, OUTER, TUNNEL, MessageServer
from tether.wire import FramingError, Headers, frame

OPEN_WAIT: Final = 10.0
"""How long a carrier waits for its upstream stream to open before the edge closes it."""

LINGER: Final = 5.0
"""How long the other direction may run on after one side ends cleanly, to carry the peer's goodbye."""

CARRIER_ENDS: Final = (*LINK_ERRORS, anyio.IncompleteRead, FramingError)
"""What ends one carrier and no other."""

FORWARDED: Final = frozenset({SESSION_HEADER})
"""Headers an edge copies from an arriving carrier's request to its upstream one.

So the balancer past the edge keeps a session's carriers on one backend too.
"""

Opener = Callable[[Headers], Awaitable[anyio.abc.ByteStream]]
"""Opens one upstream stream of gRPC messages, whose request carries the headers: a tunnel call, or a WebSocket."""

Connect = Callable[[], Awaitable[anyio.abc.ByteStream]]
"""Opens one link to the upstream: a socket, or a TLS stream on one."""


@dataclass(frozen=True, slots=True)
class Redial:
    delay: float = 0.05
    """The first wait before a redial; it doubles up to `delay_max`."""
    delay_max: float = 2.0
    heartbeat: float = 5.0
    """Seconds between pings on the outer mux."""
    heartbeat_timeout: float = 15.0
    """A ping that takes longer than this marks the outer link dead, though no error came."""


class TunnelOpener:
    """Opens tunnel calls on one outer mux, and dials a new one when it dies.

    Every carrier of an edge with a tunnel upstream is a call on this one mux.
    Without a redial, one lost link would refuse every carrier after it. Make
    one with `TunnelOpener.running`.
    """

    def __init__(self, connect: Connect, settings: Redial) -> None:
        self.settings = settings
        self.dials = 0
        """Outer muxes this opener has started, the first included."""
        self.last_failure: BaseException | None = None
        """Why the last outer mux died, or the last dial failed."""
        self._connect = connect
        self._outer: Mux | None = None
        self._changed = Signal()

    @classmethod
    @asynccontextmanager
    async def running(cls, connect: Connect, settings: Redial | None = None) -> AsyncIterator[TunnelOpener]:
        """Keep an outer mux over what *connect* opens, for the life of the block."""
        opener = cls(connect, settings or Redial())
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(opener._keep)
            try:
                yield opener
            finally:
                tasks.cancel_scope.cancel()

    async def __call__(self, headers: Headers = ()) -> anyio.abc.ByteStream:
        """A new tunnel call. It waits while the outer mux is down; the edge's `OPEN_WAIT` bounds that."""
        while True:
            outer = self._outer
            if outer is not None and outer.failure is None:
                with contextlib.suppress(*LINK_ERRORS):
                    return await outer.open(TUNNEL, headers)
            await self._changed.wait()

    async def _keep(self) -> None:
        delay = self.settings.delay
        while True:
            self.dials += 1
            try:
                async with Mux.over(await self._connect(), Side.DIALER, OUTER) as outer:
                    self._outer = outer
                    self._changed.fire()
                    delay = self.settings.delay
                    self.last_failure = await self._watch(outer)
            except* Exception as group:
                # Whatever the connect or the watch raises is one lost outer mux, kept for the report.
                self.last_failure = group.exceptions[0]
            self._outer = None
            self._changed.fire()
            await anyio.sleep(delay)
            delay = min(delay * 2, self.settings.delay_max)

    async def _watch(self, outer: Mux) -> BaseException:
        """Return once *outer* stops; raise if it goes silent."""
        while True:
            with anyio.move_on_after(self.settings.heartbeat):
                return await outer.stopped()
            with anyio.fail_after(self.settings.heartbeat_timeout):
                await outer.ping()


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


def forwarded(down: anyio.abc.ByteStream) -> Headers:
    """The headers of *down*'s request that its upstream request carries on: those in `FORWARDED`."""
    return [(name, value) for name, value in down.extra(RequestAttribute.headers, ()) if name in FORWARDED]


async def _carry(down: anyio.abc.ByteStream, open_upstream: Opener) -> None:
    try:
        with anyio.fail_after(OPEN_WAIT):
            up = await open_upstream(forwarded(down))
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
