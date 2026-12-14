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
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from typing import NamedTuple

import anyio
import anyio.abc

from pywire.session import RESERVED, AnyChannel, Channel, KeyedChannel, Kind, Session, SessionLost, Update

TOPIC = RESERVED + "topic"
"""The pattern of a subscription's label."""

GONE = (SessionLost, anyio.ClosedResourceError)
"""What a send to a subscriber raises once it left or its session is lost."""


def label(name: str) -> str:
    return "%s/%s" % (TOPIC, name)


def _check[C: Channel | KeyedChannel](subscribers: set[C], size: int) -> None:
    """`ValueError` if a subscriber's session limits messages to under *size* bytes. Drops those that left."""
    for subscriber in list(subscribers):
        try:
            subscriber._check_send(size)
        except anyio.ClosedResourceError:
            subscribers.discard(subscriber)


class Joined(NamedTuple):
    """What an ordered subscription reads first, and again after each rejoin: the publisher's snapshot."""

    snapshot: bytes


class Topic:
    """Messages in order, for every subscriber. A join gets the publisher's snapshot first.

    A send waits for a subscriber whose outbox is full, up to *cut_after*
    seconds, and then cuts it. A cut subscriber reads what it has, then
    rejoins and gets a new snapshot. A stuck subscriber so holds up a send by
    *cut_after* at most, and the others not at all.

    *snapshot* builds what a joiner reads first, such as the log so far. A
    snapshot over a subscriber's message limit leaves that subscription
    waiting. An exception from *snapshot* ends `Topics.running`.
    """

    kind = Kind.ORDERED

    def __init__(self, name: str, snapshot: Callable[[], bytes] = lambda: b"", cut_after: float = 5.0) -> None:
        self.name = name
        self.snapshot = snapshot
        self.cut_after = cut_after
        self.cuts = 0
        """Subscribers cut for being slow."""
        self._subscribers: set[Channel] = set()
        self._sending = anyio.Lock()

    async def send(self, payload: bytes) -> None:
        """To every subscriber. `ValueError`, and nothing sent, if a subscriber's session limits messages to less."""
        async with self._sending:
            _check(self._subscribers, len(payload))
            full: list[Channel] = []
            for subscriber in list(self._subscribers):
                try:
                    if not subscriber._send_nowait(payload):
                        full.append(subscriber)
                except GONE:
                    self._cut(subscriber)
            if not full:
                await anyio.lowlevel.checkpoint()
                return
            async with anyio.create_task_group() as tasks:
                for subscriber in full:
                    tasks.start_soon(self._wait_for, subscriber, payload)

    async def _wait_for(self, subscriber: Channel, payload: bytes) -> None:
        # A subscriber that left or lost its session goes too, but is no cut.
        with contextlib.suppress(*GONE):
            with anyio.move_on_after(self.cut_after):
                await subscriber.send(payload)
                return
            if subscriber in self._subscribers:
                self.cuts += 1
        self._cut(subscriber)

    def _join(self, subscriber: AnyChannel) -> None:
        """Give *subscriber* the snapshot, and each message after. No await, so no send falls between."""
        if not isinstance(subscriber, Channel):
            return
        snapshot = self.snapshot()
        try:
            if not subscriber._send_nowait(snapshot):
                raise RuntimeError("a new channel's outbox is empty, so it has room")
        except ValueError:
            return
        self._subscribers.add(subscriber)

    def _cut(self, subscriber: AnyChannel) -> None:
        if isinstance(subscriber, Channel):
            self._subscribers.discard(subscriber)
        subscriber._end()


class KeyedTopic:
    """The newest value per key, for every subscriber. A join gets every key's value; a put never waits."""

    kind = Kind.KEYED

    def __init__(self, name: str) -> None:
        self.name = name
        self.values: dict[str, bytes] = {}
        self._subscribers: set[KeyedChannel] = set()

    async def put(self, key: str, value: bytes) -> None:
        """`ValueError`, and no change, if a subscriber's session limits messages to less."""
        _check(self._subscribers, len(key) + len(value))
        self.values[key] = value
        self._publish(key, value)
        await anyio.lowlevel.checkpoint()

    async def remove(self, key: str) -> None:
        """Say *key* is gone: each subscriber receives an `Update` whose value is None."""
        if self.values.pop(key, None) is not None:
            self._publish(key, None)
        await anyio.lowlevel.checkpoint()

    def _publish(self, key: str, value: bytes | None) -> None:
        for subscriber in list(self._subscribers):
            if not _pushed(subscriber, key, value):
                self._cut(subscriber)

    def _join(self, subscriber: AnyChannel) -> None:
        """Give *subscriber* every value, and each change after. No await, so no put falls between.

        A subscriber whose session limits messages to less than a value is cut at once.
        """
        if not isinstance(subscriber, KeyedChannel):
            return
        for key, value in self.values.items():
            if not _pushed(subscriber, key, value):
                subscriber._end()
                return
        self._subscribers.add(subscriber)

    def _cut(self, subscriber: AnyChannel) -> None:
        if isinstance(subscriber, KeyedChannel):
            self._subscribers.discard(subscriber)
        subscriber._end()


def _pushed(channel: KeyedChannel, key: str, value: bytes | None) -> bool:
    """Push *value* for *key* to *channel*; False if the channel cannot take it."""
    try:
        channel._check_send(len(key) + len(value or b""))
        channel._push(key, value)
    except SessionLost, anyio.ClosedResourceError, ValueError:
        return False
    return True


type AnyTopic = Topic | KeyedTopic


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
        while True:
            try:
                received = await self._channel.receive()
            except anyio.EndOfStream:
                self._topics._leave(self._channel)
                self._channel = await self._topics.session.open_reserved(label(self._name))
                self._joined = False
                self.rejoins += 1
                continue
            if self._joined:
                return received
            self._joined = True
            return Joined(received)

    def __aiter__(self) -> AsyncIterator[Joined | bytes]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[Joined | bytes]:
        while True:
            yield await self.receive()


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
    async def subscribe_keyed(self, name: str) -> AsyncIterator[KeyedSubscription]:
        """A subscription to the peer's keyed topic *name*, for the life of the block."""
        channel = await self.session.open_reserved(label(name), KeyedChannel)
        try:
            yield KeyedSubscription(channel)
        finally:
            self._leave(channel)

    def _leave(self, channel: AnyChannel) -> None:
        channel._end()
        self._tasks.start_soon(_drain, channel)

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
                topic._cut(channel)
            channel._end()


async def _drain(channel: AnyChannel) -> None:
    """Read *channel* to the peer's `End`, so the session can forget it."""
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel.receive()
