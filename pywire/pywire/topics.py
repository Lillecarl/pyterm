"""Topics over sessions: a subscriber joins a topic by name, gets its current value, then each change.

A subscription is a channel of the topic's kind, labelled `~topic/<name>`.
The subscriber opens it and the publisher writes to it. The name travels in
the label and not as a first message, because a keyed or lossy outbox may
replace or drop a first message.

A topic belongs to no session: one topic object serves every session that
runs `Topics.running` with it, and a subscriber that leaves or whose session
is lost costs the others nothing.

A subscription to a name that the peer does not publish, or publishes with
another kind, waits until the subscriber leaves or the session is lost.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from typing import NamedTuple

import anyio
import anyio.abc
import msgspec

from pywire.session import (
    RESERVED,
    AnyChannel,
    Channel,
    KeyedChannel,
    Kind,
    LossyChannel,
    Session,
    SessionLost,
    Update,
)
from pywire.signal import Signal

TOPIC = RESERVED + "topic"
"""The pattern of a subscription's label."""

GONE = (SessionLost, anyio.ClosedResourceError)
"""What a send to a subscriber raises once it left or its session is lost."""


def label(name: str) -> str:
    return "%s/%s" % (TOPIC, name)


class Subscribers[C: Channel | KeyedChannel]:
    """A topic's subscribers, across every session it serves."""

    def __init__(self) -> None:
        self._channels: dict[int, C] = {}
        """By `id`: a channel's key is unique only within its session."""
        self._changed = Signal()

    def __len__(self) -> int:
        return len(self._channels)

    def __iter__(self) -> Iterator[C]:
        return iter(list(self._channels.values()))

    def __contains__(self, channel: object) -> bool:
        return id(channel) in self._channels

    def add(self, channel: C) -> None:
        self._channels[id(channel)] = channel
        self._changed.fire()

    def cut(self, channel: AnyChannel) -> None:
        """End the subscription on *channel*."""
        if self._channels.pop(id(channel), None) is not None:
            self._changed.fire()
        channel.close()

    def check(self, size: int) -> None:
        """`ValueError` if a subscriber's session limits messages to under *size* bytes. Cuts those that left."""
        for channel in self:
            try:
                channel._check_send(size)
            except anyio.ClosedResourceError:
                self.cut(channel)

    async def wait(self, count: int) -> None:
        """Until *count* subscribers or more have joined."""
        while len(self) < count:
            await self._changed.wait()


class Joined(NamedTuple):
    """What an ordered subscription reads first, and again after each rejoin: the publisher's snapshot, in its parts."""

    parts: tuple[bytes, ...]


class JoinRefused(Exception):
    """The publisher's snapshot has a part over this side's message limit, so the subscription cannot start."""


class Snapshot(msgspec.Struct, frozen=True, tag="snapshot"):
    """The first message of an ordered subscription: *parts* messages of the snapshot follow, then the live ones."""

    parts: int
    refused: str | None = None


_encode = msgspec.msgpack.Encoder().encode
_snapshot = msgspec.msgpack.Decoder(Snapshot)


class Topic:
    """Messages in order, for every subscriber. A join gets the publisher's snapshot first.

    A send waits for a subscriber whose outbox is full, and cuts it once it
    reads nothing for *cut_after* seconds. A cut subscriber reads what it has,
    then rejoins and gets a new snapshot. A subscriber that reads slowly but
    steadily is kept, and holds up the sends that wait for it.

    *snapshot* builds what a joiner reads first, such as the log so far, in
    parts of the publisher's choosing. Each part is one message, so each must
    fit the subscriber's message limit; one over it refuses the join, and the
    subscriber gets `JoinRefused`. The snapshot enters the subscriber's outbox
    at once, past its room. An exception from *snapshot* ends `Topics.running`.

    Change the state that *snapshot* reads, then call `send`, with no await
    between. A joiner then gets each message once: in its snapshot if the
    send began before the join, as a message if after.
    """

    kind = Kind.ORDERED

    def __init__(self, name: str, snapshot: Callable[[], Iterable[bytes]] = tuple, cut_after: float = 5.0) -> None:
        self.name = name
        self.snapshot = snapshot
        self.cut_after = cut_after
        self.cuts = 0
        """Subscribers cut for reading nothing for *cut_after*."""
        self.refused = 0
        """Joins refused for a snapshot part over the subscriber's message limit."""
        self.subscribers = Subscribers[Channel]()
        self._sending = anyio.Lock()
        self._begun = 0
        """Sends begun: the number of the next one."""
        self._joined_at: dict[int, int] = {}
        """By subscriber `id`, the number of the first send it gets: the snapshot holds those before it."""

    async def send(self, payload: bytes) -> None:
        """To every subscriber. `ValueError`, and nothing sent, if a subscriber's session limits messages to less."""
        number = self._begun
        self._begun += 1
        async with self._sending:
            self.subscribers.check(len(payload))
            full: list[Channel] = []
            for subscriber in self.subscribers:
                if self._joined_at.get(id(subscriber), 0) > number:
                    continue
                try:
                    if not subscriber.send_nowait(payload):
                        full.append(subscriber)
                except GONE:
                    self.subscribers.cut(subscriber)
            if not full:
                await anyio.lowlevel.checkpoint()
                return
            async with anyio.create_task_group() as tasks:
                for subscriber in full:
                    tasks.start_soon(self._wait_for, subscriber, payload)

    async def _wait_for(self, subscriber: Channel, payload: bytes) -> None:
        # A subscriber that left or lost its session goes too, but is no cut.
        with contextlib.suppress(*GONE):
            while True:
                # What the subscriber's application acked: it moves only as the subscriber reads.
                acked = subscriber.outbox.low
                with anyio.move_on_after(self.cut_after):
                    await subscriber.send(payload)
                    return
                if subscriber.outbox.low == acked:
                    break
            if subscriber in self.subscribers:
                self.cuts += 1
        self.subscribers.cut(subscriber)

    def _join(self, subscriber: AnyChannel) -> None:
        """Give *subscriber* the snapshot, and each message after. No await, so no send falls between."""
        if not isinstance(subscriber, Channel):
            return
        parts = list(self.snapshot())
        try:
            subscriber._send_past_room([_encode(Snapshot(len(parts))), *parts])
        except ValueError as error:
            self.refused += 1
            with contextlib.suppress(*GONE, ValueError):
                subscriber._send_past_room([_encode(Snapshot(0, str(error)))])
            subscriber.close()
            return
        kept = {id(other) for other in self.subscribers}
        self._joined_at = {ident: at for ident, at in self._joined_at.items() if ident in kept}
        self._joined_at[id(subscriber)] = self._begun
        self.subscribers.add(subscriber)


class LossyTopic:
    """The newest messages, in order, for every subscriber: a send never waits.

    Each subscriber's outbox holds *outbox* bytes. Beyond that its oldest
    unsent message drops, and the subscriber counts it in `missed`. A join
    gets nothing from before it.
    """

    kind = Kind.LOSSY

    def __init__(self, name: str, outbox: int) -> None:
        self.name = name
        self.outbox = outbox
        self.subscribers = Subscribers[LossyChannel]()

    async def send(self, payload: bytes) -> None:
        """To every subscriber. `ValueError`, and nothing sent, if a subscriber's session limits messages to less."""
        self.subscribers.check(len(payload))
        for subscriber in self.subscribers:
            try:
                subscriber.send_nowait(payload)
            except GONE:
                self.subscribers.cut(subscriber)
        await anyio.lowlevel.checkpoint()

    def _join(self, subscriber: AnyChannel) -> None:
        if isinstance(subscriber, LossyChannel):
            subscriber.hold(self.outbox)
            self.subscribers.add(subscriber)


class KeyedTopic:
    """The newest value per key, for every subscriber. A join gets every key's value; a put never waits."""

    kind = Kind.KEYED

    def __init__(self, name: str) -> None:
        self.name = name
        self.values: dict[str, bytes] = {}
        self.subscribers = Subscribers[KeyedChannel]()

    async def put(self, key: str, value: bytes) -> None:
        """`ValueError`, and no change, if a subscriber's session limits messages to less."""
        self.put_nowait(key, value)
        await anyio.lowlevel.checkpoint()

    def put_nowait(self, key: str, value: bytes) -> None:
        """As `put`, with no await: for a `finally` that a cancel runs."""
        self.subscribers.check(len(key) + len(value))
        self.values[key] = value
        self._publish(key, value)

    async def remove(self, key: str) -> None:
        """Say *key* is gone: each subscriber receives an `Update` whose value is None."""
        if self.values.pop(key, None) is not None:
            self._publish(key, None)
        await anyio.lowlevel.checkpoint()

    def _publish(self, key: str, value: bytes | None) -> None:
        for subscriber in self.subscribers:
            if not _pushed(subscriber, key, value):
                self.subscribers.cut(subscriber)

    def _join(self, subscriber: AnyChannel) -> None:
        """Give *subscriber* every value, and each change after. No await, so no put falls between.

        A subscriber whose session limits messages to less than a value is cut at once.
        """
        if not isinstance(subscriber, KeyedChannel):
            return
        for key, value in self.values.items():
            if not _pushed(subscriber, key, value):
                subscriber.close()
                return
        self.subscribers.add(subscriber)


def _pushed(channel: KeyedChannel, key: str, value: bytes | None) -> bool:
    """Push *value* for *key* to *channel*; False if the channel cannot take it."""
    try:
        channel._check_send(len(key) + len(value or b""))
        channel._push(key, value)
    except SessionLost, anyio.ClosedResourceError, ValueError:
        return False
    return True


type AnyTopic = Topic | LossyTopic | KeyedTopic


class Subscription:
    """What a subscriber reads from an ordered topic: `Joined`, then each message, and `Joined` again after a cut."""

    def __init__(self, topics: Topics, name: str, channel: Channel) -> None:
        self._topics = topics
        self._name = name
        self._channel = channel
        self._joined = False
        self.rejoins = 0
        """Times the publisher cut this subscription and it joined again."""

    async def receive(self) -> Joined | bytes:
        """The next message, or `Joined` first and after each rejoin. `JoinRefused` if the snapshot cannot come."""
        while True:
            try:
                if self._joined:
                    return await self._channel.receive()
                joined = await self._join()
            except anyio.EndOfStream:
                self._topics._leave(self._channel)
                self._channel = await self._topics.session.open_reserved(label(self._name))
                self._joined = False
                self.rejoins += 1
                continue
            self._joined = True
            return joined

    async def _join(self) -> Joined:
        header = _snapshot.decode(await self._channel.receive())
        if header.refused is not None:
            raise JoinRefused(header.refused)
        return Joined(tuple([await self._channel.receive() for _ in range(header.parts)]))

    def __aiter__(self) -> AsyncIterator[Joined | bytes]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[Joined | bytes]:
        while True:
            yield await self.receive()


class LossySubscription:
    """What a subscriber reads from a lossy topic: the newest messages, in order."""

    def __init__(self, channel: LossyChannel) -> None:
        self._channel = channel

    @property
    def missed(self) -> int:
        """Messages that never arrived: dropped for newer ones, or lost with a carrier."""
        return self._channel.missed

    async def receive(self) -> bytes:
        """The next message. `EndOfStream` once the publisher ended the subscription."""
        return await self._channel.receive()

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[bytes]:
        with contextlib.suppress(anyio.EndOfStream):
            while True:
                yield await self._channel.receive()


class KeyedSubscription:
    """What a subscriber reads from a keyed topic: each key's newest value."""

    def __init__(self, channel: KeyedChannel) -> None:
        self._channel = channel

    async def receive(self) -> Update:
        """The next update. `EndOfStream` once the publisher ended the subscription."""
        return await self._channel.receive()

    def __aiter__(self) -> AsyncIterator[Update]:
        return self._updates()

    async def _updates(self) -> AsyncIterator[Update]:
        with contextlib.suppress(anyio.EndOfStream):
            while True:
                yield await self._channel.receive()


class Topics:
    """Publishes *topics* to the peer of *session*, and subscribes to the peer's topics."""

    def __init__(self, session: Session, topics: Iterable[AnyTopic], tasks: anyio.abc.TaskGroup) -> None:
        self.session = session
        self.topics = {topic.name: topic for topic in topics}
        self._tasks = tasks

    @classmethod
    @asynccontextmanager
    async def running(cls, session: Session, topics: Iterable[AnyTopic] = ()) -> AsyncIterator[Topics]:
        """Publish for the life of the block. On exit, each subscription served here ends."""
        async with anyio.create_task_group() as tasks:
            served = cls(session, topics, tasks)
            tasks.start_soon(served._serve)
            try:
                yield served
            finally:
                tasks.cancel_scope.cancel()

    @asynccontextmanager
    async def subscribe(self, name: str) -> AsyncIterator[Subscription]:
        """A subscription to the peer's ordered topic *name*, for the life of the block."""
        subscription = Subscription(self, name, await self.session.open_reserved(label(name)))
        try:
            yield subscription
        finally:
            self._leave(subscription._channel)

    @asynccontextmanager
    async def subscribe_lossy(self, name: str) -> AsyncIterator[LossySubscription]:
        """A subscription to the peer's lossy topic *name*, for the life of the block."""
        channel = await self.session.open_reserved(label(name), LossyChannel)
        try:
            yield LossySubscription(channel)
        finally:
            self._leave(channel)

    @asynccontextmanager
    async def subscribe_keyed(self, name: str) -> AsyncIterator[KeyedSubscription]:
        """A subscription to the peer's keyed topic *name*, for the life of the block."""
        channel = await self.session.open_reserved(label(name), KeyedChannel)
        try:
            yield KeyedSubscription(channel)
        finally:
            self._leave(channel)

    def _leave(self, channel: AnyChannel) -> None:
        # `running` may have ended, and its tasks with it: the session reads the channel to its end.
        self.session.abandon(channel)

    async def _serve(self) -> None:
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while True:
                channel = await self.session.accept_reserved(TOPIC)
                self._tasks.start_soon(self._publish, channel)

    async def _publish(self, channel: AnyChannel) -> None:
        """Serve the subscription on *channel* until the subscriber leaves."""
        topic = self.topics.get(channel.label.partition("/")[2])
        if topic is not None and channel.kind is not topic.kind:
            topic = None
        try:
            if topic is not None:
                topic._join(channel)
            await _drain(channel)
        finally:
            if topic is not None:
                topic.subscribers.cut(channel)
            # Cancelled with `running`, the drain above stops short: the session reads on.
            self.session.abandon(channel)


async def _drain(channel: AnyChannel) -> None:
    """Read *channel* to the peer's `End`, so the session can forget it."""
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel.receive()
