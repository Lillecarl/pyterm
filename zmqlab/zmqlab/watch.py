"""
Whether a link is up, from the events of its lanes' sockets.

**ZeroMQ hides the connection.** A send to a peer that is gone queues and
returns; a peer that comes back is connected again with no word to the
program. pymux has to know: a mirror shows that its owner is away, and a
link that comes back owes the whole tree again.

So each lane's socket has a monitor, and a lane is up from the handshake
it completes to the disconnect that ends it. The link is up while every
lane is. The link attaches each monitor before the lane binds or dials,
or the handshake that comes first is missed.

A peer that stops answering without closing anything, a frozen process
or a dead network, closes nothing for the kernel to see: ZMTP's
heartbeats (`ZMQ_HEARTBEAT_IVL` and `ZMQ_HEARTBEAT_TIMEOUT`) drop it.
Measured: three pings of 0.1 s found a frozen peer 0.4 s after it froze.
The kernel then takes the reconnect while the peer is still frozen, and
only the handshake waits for it, so a lane is up at the handshake and
not at the connect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import anyio
import zmq
import zmq.asyncio
from zmq.utils.monitor import parse_monitor_message

if TYPE_CHECKING:
    from .lanes import Lane
    from .link import Link

__all__ = ["WATCHED", "LinkWatch"]

#: The monitor events that move a lane up or down.
WATCHED: Final = zmq.EVENT_HANDSHAKE_SUCCEEDED | zmq.EVENT_DISCONNECTED


class LinkWatch:
    """
    Whether every lane of a link is up, as its sockets' monitors say.

    A lane counts its connections, not a flag: while a frozen peer comes
    back, the binding end holds the old connection and the new one, and
    the old one's disconnect comes after the new one's handshake.
    """

    def __init__(self, link: Link) -> None:
        self.link = link
        self.connections: dict[Lane, int] = dict.fromkeys(link.sockets, 0)
        #: Set at each change of `up`, then replaced.
        self._changed = anyio.Event()
        #: How often the link went up, and down: a reconnect counts once each.
        self.ups = 0
        self.downs = 0

    @property
    def lanes_up(self) -> dict[Lane, bool]:
        return {lane: count > 0 for lane, count in self.connections.items()}

    @property
    def up(self) -> bool:
        return all(self.lanes_up.values())

    async def run(self) -> None:
        "Follow every lane's monitor until cancelled. Each monitor has this one reader."
        async with anyio.create_task_group() as tasks:
            for lane, monitor in self.link.monitors.items():
                tasks.start_soon(self._follow, lane, monitor)

    async def _follow(self, lane: Lane, monitor: zmq.asyncio.Socket) -> None:
        while True:
            event = parse_monitor_message(await monitor.recv_multipart())["event"]
            was = self.up
            if event == zmq.EVENT_HANDSHAKE_SUCCEEDED:
                self.connections[lane] += 1
            else:
                self.connections[lane] = max(0, self.connections[lane] - 1)
            self.link.connection_changed(lane)
            if self.up != was:
                if self.up:
                    self.ups += 1
                else:
                    self.downs += 1
                changed, self._changed = self._changed, anyio.Event()
                changed.set()

    async def until(self, up: bool) -> None:
        "Wait until the link is up, or down."
        while self.up != up:
            await self._changed.wait()
