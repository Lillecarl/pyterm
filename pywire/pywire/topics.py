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
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

import anyio
import anyio.abc

from pywire.session import RESERVED, AnyChannel, KeyedChannel, Kind, Session, SessionLost, Update

TOPIC = RESERVED + "topic"
"""The pattern of a subscription's label."""


def label(name: str) -> str:
    return "%s/%s" % (TOPIC, name)


class KeyedTopic:
    """The newest value per key, for every subscriber. A join gets every key's value; a put never waits."""

    kind = Kind.KEYED

    def __init__(self, name: str) -> None:
        self.name = name
        self.values: dict[str, bytes] = {}
        self._subscribers: set[KeyedChannel] = set()

    async def put(self, key: str, value: bytes) -> None:
        """`ValueError`, and no change, if a subscriber's session limits messages to less."""
        for subscriber in list(self._subscribers):
            try:
                subscriber._check_send(len(key) + len(value))
            except anyio.ClosedResourceError:
                self._cut(subscriber)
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

    def _join(self, subscriber: AnyChannel) -> bool:
        """Give *subscriber* every value, and each change after. No await, so no put falls between.

        A subscriber whose session limits messages to less than a value is cut at once.
        """
        if not isinstance(subscriber, KeyedChannel):
            return False
        for key, value in self.values.items():
            if not _pushed(subscriber, key, value):
                return False
        self._subscribers.add(subscriber)
        return True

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


type AnyTopic = KeyedTopic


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
    async def subscribe_keyed(self, name: str) -> AsyncIterator[KeyedSubscription]:
        """A subscription to the peer's keyed topic *name*, for the life of the block."""
        channel = await self.session.open_reserved(label(name), KeyedChannel)
        try:
            yield KeyedSubscription(channel)
        finally:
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
            if topic is not None and not topic._join(channel):
                topic._cut(channel)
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
