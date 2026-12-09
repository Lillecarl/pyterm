"""
One link between two ends: a socket per lane on each, bound on one end
and connected on the other (`zmqlab.lanes`).

The ends are alike once connected: a DEALER on each, so either sends
when it likes. A server's link to a peer and a client's link to its
server are both this.

An ordered lane delivers every message once and in order across a
reconnect, which ZeroMQ alone does not (`zmqlab.reliable`). That takes
tasks: a reader per ordered lane, which acknowledges what arrives, and a
sender of acknowledgements and of resends. `Link.run` runs them and the
link's watch; `opened` is the usual way in.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

import anyio
import anyio.abc
import zmq
import zmq.asyncio

from .lanes import DELIVERY_OF, HIGH_WATER_OF, LANE_OF, Delivery, Kind, Lane
from .reliable import ACK, DATA, Ack, InOrder, Numbered, Outbox
from .watch import WATCHED, LinkWatch

if TYPE_CHECKING:
    from pathlib import Path

    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

__all__ = ["Counts", "End", "Link", "Message", "endpoint", "opened"]


class End(StrEnum):
    "Which end of a link: the one that binds its lanes, or the one that dials them."

    BINDS = "binds"
    DIALS = "dials"


type Message = tuple[Kind, bytes]


@dataclass(slots=True)
class Counts:
    "Messages one lane has sent, given to its reader, and sent again."

    sent: int = 0
    received: int = 0
    resent: int = 0


def endpoint(base: Path, lane: Lane) -> str:
    "Where one lane of a link listens: a Unix socket beside the others."
    return "ipc://%s.%s" % (base, lane)


def frames_of(message: Numbered[Message]) -> list[bytes]:
    kind, payload = message.item
    return [DATA.pack(message.sender, message.base, message.number), kind.encode(), payload]


class Link:
    """
    One end of a link. `lane_of` says which lane each kind goes on; a
    test gives every kind one lane to see what lanes are for.

    `heartbeat` is the seconds between ZMTP pings on each lane. A lane
    whose peer has not answered in three of them is dropped, which is how
    a peer that stops without closing anything is found (`zmqlab.watch`).

    An ordered lane loses nothing within one connection, so it sends again
    only around a change of connection: what is not acknowledged at each
    connection event of the lane, once more `resend_after` seconds later
    (a send can go into a dying connection after its event came, and be
    the last one, which no gap would show), and when the receiver says a
    later message waits on a gap, at most once per `resend_after`.

    A resend never waits for room: duplicates queued in front of new
    messages would block the sender, and a test froze on exactly that
    while its peer was stopped. A round stops where the queue is full.
    """

    def __init__(
        self,
        context: zmq.asyncio.Context,
        base: Path,
        end: End,
        lane_of: Mapping[Kind, Lane] = LANE_OF,
        heartbeat: float | None = None,
        resend_after: float = 1.0,
    ) -> None:
        self.lane_of = dict(lane_of)
        self.resend_after = resend_after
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
        self.counts = {lane: Counts() for lane in self.sockets}
        ordered = [lane for lane in self.sockets if DELIVERY_OF[lane] is Delivery.ORDERED]
        self.outboxes: dict[Lane, Outbox[Message]] = {lane: Outbox() for lane in ordered}
        self.in_order: dict[Lane, InOrder[Message]] = {lane: InOrder() for lane in ordered}
        #: What the reader put in order and nobody received yet. Bounded
        #: like the socket, so a lane nobody reads still pushes back.
        self._inbox: dict[Lane, tuple[MemoryObjectSendStream[Message], MemoryObjectReceiveStream[Message]]] = {
            lane: anyio.create_memory_object_stream[Message](HIGH_WATER_OF[lane]) for lane in ordered
        }
        #: Set when an ordered lane has an acknowledgement to send, or
        #: something that may want sending again; each then replaced.
        self._ack_due = {lane: anyio.Event() for lane in ordered}
        self._wake = {lane: anyio.Event() for lane in ordered}
        self._again_now = dict.fromkeys(ordered, False)
        #: A resend is due `resend_after` after the last connection event.
        self._again_later = dict.fromkeys(ordered, False)
        self._gap_answered_at = dict.fromkeys(ordered, -math.inf)
        self.watch = LinkWatch(self)

    def ready(self, lane: Lane) -> int:
        "Messages in order that nobody received yet."
        return self._inbox[lane][1].statistics().current_buffer_used

    async def run(self, *, task_status: anyio.abc.TaskStatus[None] = anyio.TASK_STATUS_IGNORED) -> None:
        "Run the watch, and each ordered lane's reader and senders, until cancelled."
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self.watch.run)
            for lane in self.outboxes:
                tasks.start_soon(self._read, lane)
                tasks.start_soon(self._acknowledge, lane)
                tasks.start_soon(self._resend, lane)
            task_status.started()

    def connection_changed(self, lane: Lane) -> None:
        "A connection of `lane` came or went: what it held may be gone."
        if lane in self.outboxes:
            self._again_now[lane] = self._again_later[lane] = True
            self._wake[lane] = _fired(self._wake[lane])

    def _only_kind(self, lane: Lane) -> Kind:
        "The one kind a latest lane carries: conflate takes no second frame to name it."
        (kind,) = [kind for kind, each in self.lane_of.items() if each is lane]
        return kind

    async def send(self, kind: Kind, payload: bytes) -> None:
        lane = self.lane_of[kind]
        if DELIVERY_OF[lane] is Delivery.LATEST:
            await self.sockets[lane].send_multipart([payload])
        else:
            message = self.outboxes[lane].numbered((kind, payload))
            await self.sockets[lane].send_multipart(frames_of(message))
        self.counts[lane].sent += 1

    async def receive(self, lane: Lane) -> Message:
        "The next message of one lane. Each lane has its own reader, so none waits for another."
        if DELIVERY_OF[lane] is Delivery.LATEST:
            (payload,) = await self.sockets[lane].recv_multipart()
            message = (self._only_kind(lane), payload)
        else:
            message = await self._inbox[lane][1].receive()
        self.counts[lane].received += 1
        return message

    async def _read(self, lane: Lane) -> None:
        socket = self.sockets[lane]
        in_order = self.in_order[lane]
        inbox = self._inbox[lane][0]
        while True:
            frames = await socket.recv_multipart()
            if len(frames) == 1:
                ack = Ack(*ACK.unpack(frames[0]))
                self.outboxes[lane].acked(ack)
                now = anyio.current_time()
                if ack.gap and now - self._gap_answered_at[lane] >= self.resend_after:
                    self._gap_answered_at[lane] = now
                    self._again_now[lane] = True
                    self._wake[lane] = _fired(self._wake[lane])
                continue
            header, kind, payload = frames
            sender, base, number = DATA.unpack(header)
            ready = in_order.arrived(Numbered(sender, base, number, (Kind(kind.decode()), payload)))
            self._ack_due[lane] = _fired(self._ack_due[lane])
            for message in ready:
                await inbox.send(message)

    async def _acknowledge(self, lane: Lane) -> None:
        "Send the latest acknowledgement: it covers every arrival since the last one sent."
        in_order = self.in_order[lane]
        while True:
            await self._ack_due[lane].wait()
            if (ack := in_order.ack) is not None:
                await self.sockets[lane].send_multipart([ACK.pack(ack.sender, ack.expected, ack.gap)])

    async def _resend(self, lane: Lane) -> None:
        while True:
            wake = self._wake[lane]
            with anyio.move_on_after(self.resend_after if self._again_later[lane] else math.inf) as waited:
                await wake.wait()
            if waited.cancelled_caught:
                self._again_later[lane] = False
            elif self._again_now[lane]:
                self._again_now[lane] = False
            else:
                continue
            await self._send_again(lane)

    async def _send_again(self, lane: Lane) -> None:
        "Send what is not acknowledged, as far as the queue has room."
        socket = self.sockets[lane]
        for message in self.outboxes[lane].again():
            if not socket.get(zmq.EVENTS) & zmq.POLLOUT:
                return
            await socket.send_multipart(frames_of(message))
            self.counts[lane].resent += 1

    def close(self) -> None:
        for socket in [*self.monitors.values(), *self.sockets.values()]:
            socket.close(linger=0)


def _fired(event: anyio.Event) -> anyio.Event:
    "Set `event` for whoever waits on it, and give the one to wait on next."
    event.set()
    return anyio.Event()


@contextlib.asynccontextmanager
async def opened(
    context: zmq.asyncio.Context,
    base: Path,
    end: End,
    lane_of: Mapping[Kind, Lane] = LANE_OF,
    heartbeat: float | None = None,
    resend_after: float = 1.0,
) -> AsyncIterator[Link]:
    "A `Link` with its tasks running, closed on the way out."
    link = Link(context, base, end, lane_of, heartbeat, resend_after)
    try:
        async with anyio.create_task_group() as tasks:
            await tasks.start(link.run)
            yield link
            tasks.cancel_scope.cancel()
    finally:
        link.close()
