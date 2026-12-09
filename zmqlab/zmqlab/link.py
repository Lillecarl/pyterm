"""
One link between two ends: a socket per lane on each, bound on one end
and connected on the other (`zmqlab.lanes`).

The ends are alike once connected: a DEALER on each, so either sends
when it likes. A server's link to a peer and a client's link to its
server are both this.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING

import zmq
import zmq.asyncio

from .lanes import DELIVERY_OF, HIGH_WATER_OF, LANE_OF, Delivery, Kind, Lane
from .watch import WATCHED

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["End", "Link", "Message", "endpoint"]


class End(StrEnum):
    "Which end of a link: the one that binds its lanes, or the one that dials them."

    BINDS = "binds"
    DIALS = "dials"


type Message = tuple[Kind, bytes]


def endpoint(base: Path, lane: Lane) -> str:
    "Where one lane of a link listens: a Unix socket beside the others."
    return "ipc://%s.%s" % (base, lane)


class Link:
    """
    One end of a link. `lane_of` says which lane each kind goes on; a
    test gives every kind one lane to see what lanes are for.

    `heartbeat` is the seconds between ZMTP pings on each lane. A lane
    whose peer has not answered in three of them is dropped, which is how
    a peer that stops without closing anything is found (`zmqlab.watch`).
    """

    def __init__(
        self,
        context: zmq.asyncio.Context,
        base: Path,
        end: End,
        lane_of: Mapping[Kind, Lane] = LANE_OF,
        heartbeat: float | None = None,
    ) -> None:
        self.lane_of = dict(lane_of)
        self.sockets: dict[Lane, zmq.asyncio.Socket] = {}
        #: Each lane's monitor, attached before the lane binds or dials:
        #: one attached after misses the handshake (`zmqlab.watch`).
        self.monitors: dict[Lane, zmq.asyncio.Socket] = {}
        for lane in sorted(set(self.lane_of.values())):
            socket = context.socket(zmq.DEALER)
            socket.setsockopt(zmq.LINGER, 0)
            socket.setsockopt(zmq.SNDHWM, HIGH_WATER_OF[lane])
            socket.setsockopt(zmq.RCVHWM, HIGH_WATER_OF[lane])
            if DELIVERY_OF[lane] is Delivery.LATEST:
                socket.setsockopt(zmq.CONFLATE, 1)
            if heartbeat is not None:
                socket.setsockopt(zmq.HEARTBEAT_IVL, round(heartbeat * 1000))
                socket.setsockopt(zmq.HEARTBEAT_TIMEOUT, round(heartbeat * 3000))
            self.monitors[lane] = socket.get_monitor_socket(WATCHED)
            if end is End.BINDS:
                socket.bind(endpoint(base, lane))
            else:
                socket.connect(endpoint(base, lane))
            self.sockets[lane] = socket

    def _only_kind(self, lane: Lane) -> Kind:
        "The one kind a latest lane carries: conflate takes no second frame to name it."
        (kind,) = [kind for kind, each in self.lane_of.items() if each is lane]
        return kind

    async def send(self, kind: Kind, payload: bytes) -> None:
        lane = self.lane_of[kind]
        if DELIVERY_OF[lane] is Delivery.LATEST:
            await self.sockets[lane].send_multipart([payload])
        else:
            await self.sockets[lane].send_multipart([kind.encode(), payload])

    async def receive(self, lane: Lane) -> Message:
        "The next message of one lane. Each lane has its own reader, so none waits for another."
        frames = await self.sockets[lane].recv_multipart()
        if DELIVERY_OF[lane] is Delivery.LATEST:
            (payload,) = frames
            return self._only_kind(lane), payload
        kind, payload = frames
        return Kind(kind.decode()), payload

    def close(self) -> None:
        for socket in [*self.monitors.values(), *self.sockets.values()]:
            socket.close(linger=0)
