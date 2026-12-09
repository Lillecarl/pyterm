"""
A ZeroMQ socket that anyio drives, on asyncio and on trio.

pyzmq's own async API is asyncio's alone. This one waits on the socket's
file descriptor through `anyio.wait_readable`, which every backend has.

**The descriptor is not the socket.** `ZMQ_FD` turns readable when the
socket's events *may* have changed, and only `ZMQ_EVENTS` says which are
ready. It is edge-triggered: reading `ZMQ_EVENTS`, or any send or receive,
can take the edge without anyone waiting seeing it. So a task never waits
on the descriptor while the events it wants are already there, and every
send or receive wakes the one task that waits, to look again.

**One task waits on the descriptor at a time.** anyio refuses two waiters
on one descriptor, and a sender and a receiver may both wait. The first
one watches; the others wait on an event the watcher sets when it wakes.
"""

from __future__ import annotations

from typing import Final

import anyio
import zmq

__all__ = ["READABLE", "WRITABLE", "AnyioSocket"]

#: What `ZMQ_EVENTS` says when a message waits to be received.
READABLE: Final = zmq.POLLIN
#: What `ZMQ_EVENTS` says when a message would be taken without waiting.
WRITABLE: Final = zmq.POLLOUT


class AnyioSocket:
    "One ZeroMQ socket, sent to and received from by anyio tasks."

    def __init__(self, socket: zmq.Socket[bytes]) -> None:
        self.socket = socket
        self._fd: int = socket.getsockopt(zmq.FD)
        self._changed = anyio.Event()
        self._watching: anyio.CancelScope | None = None

    def _events(self) -> int:
        return int(self.socket.getsockopt(zmq.EVENTS))

    def _kick(self) -> None:
        """
        Something was sent or received: the events may have changed, and
        the edge that says so may be gone. Wake whoever waits, to look.
        """
        changed, self._changed = self._changed, anyio.Event()
        changed.set()
        if self._watching is not None:
            self._watching.cancel()

    async def _until(self, wanted: int) -> None:
        "Wait until `ZMQ_EVENTS` holds `wanted`."
        while not self._events() & wanted:
            if self._watching is not None:
                await self._changed.wait()
                continue
            with anyio.CancelScope() as self._watching:
                try:
                    await anyio.wait_readable(self._fd)
                finally:
                    self._watching = None
            changed, self._changed = self._changed, anyio.Event()
            changed.set()

    async def send(self, frames: list[bytes]) -> None:
        "Send one message of `frames`, waiting while the high-water mark holds it."
        while True:
            try:
                self.socket.send_multipart(frames, zmq.NOBLOCK)
            except zmq.Again:
                await self._until(WRITABLE)
            else:
                self._kick()
                return

    async def receive(self) -> list[bytes]:
        "The next message, as its frames."
        while True:
            try:
                frames = self.socket.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                await self._until(READABLE)
            else:
                self._kick()
                return frames

    def close(self) -> None:
        self.socket.close(linger=0)
