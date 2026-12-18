"""
A link's lanes over one SSH connection, carried by us and not by ZeroMQ.

ZeroMQ dials and binds its own transports, and SSH is not one of them.
`ZMQ_USE_FD` hands libzmq a socket that already *listens*, never one
already connected, so an SSH channel cannot be given to it as it is.

So the near end's lanes dial Unix sockets here, which this listens on.
Each connection ZeroMQ makes opens a channel on the SSH connection to the
far end's socket for that lane (a direct-streamlocal channel, what
`ssh -L path:path` asks for), and two tasks carry the bytes each way.
Every lane is its own channel, with its own SSH flow-control window, on
one TCP connection.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import anyio
import anyio.abc
import asyncssh

from .lanes import Lane

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["CHUNK", "Backhaul", "Carried", "path_of"]

#: The most bytes one read takes off a channel or a socket.
CHUNK: Final = 65_536


@dataclass(slots=True)
class Carried:
    "What one lane's channels carried: bytes out to the far end, bytes back, channels opened."

    out: int = 0
    back: int = 0
    channels: int = 0


def path_of(base: Path, lane: Lane) -> Path:
    "The Unix socket of one lane, as `link.endpoint` names it."
    return base.parent / ("%s.%s" % (base.name, lane))


class Backhaul:
    """
    Carry the lanes ZeroMQ dials at `here` to the lanes the far end binds
    at `there`, over `ssh`. Counts the bytes each lane carried each way.
    """

    def __init__(self, ssh: asyncssh.SSHClientConnection, here: Path, there: Path) -> None:
        self.ssh = ssh
        self.here = here
        self.there = there
        self.carried = {lane: Carried() for lane in Lane}
        #: Why the far end last refused a lane's channel.
        self.refused: dict[Lane, str] = {}

    async def run(self, *, task_status: anyio.abc.TaskStatus[None] = anyio.TASK_STATUS_IGNORED) -> None:
        "Listen for every lane, say so, and carry each connection until cancelled."
        listeners = [(lane, await anyio.create_unix_listener(path_of(self.here, lane))) for lane in Lane]
        task_status.started()
        async with anyio.create_task_group() as tasks:
            for lane, listener in listeners:
                tasks.start_soon(listener.serve, self._carrier(lane))

    def _carrier(self, lane: Lane) -> Callable[[anyio.abc.SocketStream], Awaitable[None]]:
        """
        What carries one connection of `lane`. ZMTP never half-closes, so
        the end of either direction ends both. A channel the far end
        refuses drops the connection here, and ZeroMQ dials again.
        """

        async def carry(local: anyio.abc.SocketStream) -> None:
            async with local:
                try:
                    reader, writer = await self.ssh.open_unix_connection(str(path_of(self.there, lane)))
                except (asyncssh.Error, OSError) as error:
                    self.refused[lane] = str(error)
                    return
                carried = self.carried[lane]
                carried.channels += 1

                async def out(scope: anyio.CancelScope) -> None:
                    with contextlib.suppress(anyio.BrokenResourceError, ConnectionError):
                        async for data in local:
                            carried.out += len(data)
                            writer.write(data)
                            await writer.drain()
                    scope.cancel()

                async def back(scope: anyio.CancelScope) -> None:
                    with contextlib.suppress(anyio.BrokenResourceError, anyio.ClosedResourceError, ConnectionError):
                        while data := await reader.read(CHUNK):
                            carried.back += len(data)
                            await local.send(data)
                    scope.cancel()

                try:
                    async with anyio.create_task_group() as tasks:
                        tasks.start_soon(out, tasks.cancel_scope)
                        tasks.start_soon(back, tasks.cancel_scope)
                finally:
                    writer.close()

        return carry
