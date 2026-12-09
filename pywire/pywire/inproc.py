"""An in-process byte pipe that can stall and break on command.

Each direction holds at most `capacity` bytes, like a socket's buffers, so a
writer whose reader stops waits for room the way it would on a real link.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import anyio
import anyio.abc
import anyio.lowlevel

from pywire.signal import Signal


@dataclass
class _Flow:
    """One direction of the pipe."""

    capacity: int
    buffer: bytearray = field(default_factory=bytearray)
    stalled: bool = False
    eof: bool = False
    broken: bool = False
    reader_closed: bool = False
    changed: Signal = field(default_factory=Signal)


class InprocStream(anyio.abc.ByteStream):
    def __init__(self, inbound: _Flow, outbound: _Flow) -> None:
        self._inbound = inbound
        self._outbound = outbound
        self._closed = False

    async def send(self, item: bytes) -> None:
        await anyio.lowlevel.checkpoint()
        view = memoryview(item)
        flow = self._outbound
        while view:
            if self._closed:
                raise anyio.ClosedResourceError
            if flow.eof:
                raise anyio.ClosedResourceError("sent after EOF")
            if flow.broken or flow.reader_closed:
                raise anyio.BrokenResourceError
            room = flow.capacity - len(flow.buffer)
            if room <= 0:
                await flow.changed.wait()
                continue
            flow.buffer += view[:room]
            view = view[room:]
            flow.changed.fire()

    async def receive(self, max_bytes: int = 65536) -> bytes:
        await anyio.lowlevel.checkpoint()
        flow = self._inbound
        while True:
            if self._closed:
                raise anyio.ClosedResourceError
            if flow.broken:
                raise anyio.BrokenResourceError
            if flow.buffer and not flow.stalled:
                data = bytes(flow.buffer[:max_bytes])
                del flow.buffer[:max_bytes]
                flow.changed.fire()
                return data
            if flow.eof and not flow.buffer:
                raise anyio.EndOfStream
            await flow.changed.wait()

    async def send_eof(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._outbound.eof = True
        self._outbound.changed.fire()

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._closed = True
        self._outbound.eof = True
        self._inbound.reader_closed = True
        for flow in (self._inbound, self._outbound):
            flow.changed.fire()


class Faults:
    """What a test does to a pipe: hold its bytes back, let them go, or cut it."""

    def __init__(self, forward: _Flow, backward: _Flow) -> None:
        self._forward = forward
        self._backward = backward

    def _flows(self, forward: bool, backward: bool) -> list[_Flow]:
        return [flow for flow, chosen in ((self._forward, forward), (self._backward, backward)) if chosen]

    def stall(self, *, forward: bool = True, backward: bool = True) -> None:
        """Hold back delivery. Writers go on until the buffers fill."""
        for flow in self._flows(forward, backward):
            flow.stalled = True
            flow.changed.fire()

    def resume(self) -> None:
        for flow in (self._forward, self._backward):
            flow.stalled = False
            flow.changed.fire()

    def cut(self) -> None:
        """Break both ends: every pending and later call raises BrokenResourceError."""
        for flow in (self._forward, self._backward):
            flow.broken = True
            flow.buffer.clear()
            flow.changed.fire()


def pipe(capacity: int = 65536) -> tuple[InprocStream, InprocStream, Faults]:
    """Two connected ends, and the faults of the link between them.

    Forward is from the first end to the second.
    """
    forward = _Flow(capacity)
    backward = _Flow(capacity)
    return InprocStream(backward, forward), InprocStream(forward, backward), Faults(forward, backward)
