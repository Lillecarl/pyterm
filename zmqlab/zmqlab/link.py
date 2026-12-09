"""
One link between two ends: a socket per lane on each, bound on one end
and connected on the other (`zmqlab.lanes`).

The ends are alike once connected: a DEALER on each, so either sends
when it likes. A server's link to a peer and a client's link to its
server are both this.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

import zmq
import zmq.asyncio

from .lanes import DELIVERY_OF, HIGH_WATER_OF, LANE_OF, Delivery, Kind, Lane
from .order import HEADER, InOrder, Numbered, Numbering
from .watch import WATCHED

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["Counts", "End", "Link", "Message", "endpoint"]


class End(StrEnum):
    "Which end of a link: the one that binds its lanes, or the one that dials them."

    BINDS = "binds"
    DIALS = "dials"


type Message = tuple[Kind, bytes]


@dataclass(slots=True)
class Counts:
    "Messages one lane has sent, and given to its reader."

    sent: int = 0
    received: int = 0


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
        ordered = [lane for lane in self.sockets if DELIVERY_OF[lane] is Delivery.ORDERED]
        self.numbering = {lane: Numbering() for lane in ordered}
        self.in_order: dict[Lane, InOrder[Message]] = {lane: InOrder() for lane in ordered}
        self.ready: dict[Lane, deque[Message]] = {lane: deque() for lane in ordered}
        self.counts = {lane: Counts() for lane in self.sockets}

    def _only_kind(self, lane: Lane) -> Kind:
        "The one kind a latest lane carries: conflate takes no second frame to name it."
        (kind,) = [kind for kind, each in self.lane_of.items() if each is lane]
        return kind

    async def send(self, kind: Kind, payload: bytes) -> None:
        lane = self.lane_of[kind]
        if DELIVERY_OF[lane] is Delivery.LATEST:
            await self.sockets[lane].send_multipart([payload])
        else:
            header = self.numbering[lane].next_header()
            await self.sockets[lane].send_multipart([header, kind.encode(), payload])
        self.counts[lane].sent += 1

    async def receive(self, lane: Lane) -> Message:
        "The next message of one lane. Each lane has its own reader, so none waits for another."
        message = await self._next(lane)
        self.counts[lane].received += 1
        return message

    async def _next(self, lane: Lane) -> Message:
        if DELIVERY_OF[lane] is Delivery.LATEST:
            (payload,) = await self.sockets[lane].recv_multipart()
            return self._only_kind(lane), payload
        ready = self.ready[lane]
        while not ready:
            header, kind, payload = await self.sockets[lane].recv_multipart()
            sender, number = HEADER.unpack(header)
            message = (Kind(kind.decode()), payload)
            ready.extend(self.in_order[lane].arrived(Numbered(sender, number, message)))
        return ready.popleft()

    def close(self) -> None:
        for socket in [*self.monitors.values(), *self.sockets.values()]:
            socket.close(linger=0)
