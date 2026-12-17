"""What a topic promises: the current value at join, each change after, and one subscriber costs the others nothing."""

from __future__ import annotations

import random

import anyio
import pytest
from test_rpc import close, leave_nothing_behind
from test_session import a_session_over

from pywire.session import Settings, Update
from pywire.topics import Joined, JoinRefused, KeyedSubscription, KeyedTopic, LossyTopic, Topic, Topics


async def updates(subscription: KeyedSubscription, count: int) -> list[Update]:
    return [await subscription.receive() for _ in range(count)]


class Log:
    """A publisher's state: the lines so far, and the topic that sends each new one."""

    def __init__(self, cut_after: float = 5.0) -> None:
        self.lines: list[bytes] = []
        self.topic = Topic("log", lambda: list(self.lines), cut_after)

    async def write(self, line: bytes) -> None:
        self.lines.append(line)
        await self.topic.send(line)


async def test_an_ordered_subscriber_gets_the_snapshot_then_each_message_in_order(carrier: str) -> None:
    log = Log()
    await log.write(b"one")
    await log.write(b"two")
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Topics.running(sessions.listener, [log.topic]),
            Topics.running(sessions.dialer) as topics,
        ):
            async with topics.subscribe("log") as subscription:
                assert await subscription.receive() == Joined((b"one", b"two"))
                for number in range(20):
                    await log.write(b"%d" % (number,))
                assert [await subscription.receive() for _ in range(20)] == [b"%d" % (n,) for n in range(20)]
            await leave_nothing_behind(sessions)
            assert not log.topic.subscribers


async def test_a_slow_subscriber_is_cut_reads_what_it_has_and_rejoins_with_a_new_snapshot() -> None:
    """The fast subscriber gets every line while the slow one reads nothing, and a send waits one bound at most."""
    log = Log(cut_after=0.2)
    line = b"x" * 1000
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(outbox=10_000)) as sessions,
            Topics.running(sessions.listener, [log.topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as slow,
            topics.subscribe("log") as fast,
        ):
            assert await slow.receive() == await fast.receive() == Joined(())
            for number in range(100):
                with anyio.fail_after(1):
                    await log.write(b"%d %s" % (number, line))
                assert await fast.receive() == b"%d %s" % (number, line)
            assert log.topic.cuts == 1
            assert fast.rejoins == 0
            backlog: list[bytes] = []
            while not isinstance(received := await slow.receive(), Joined):
                backlog.append(received)
            assert backlog == [b"%d %s" % (number, line) for number in range(len(backlog))]
            assert len(backlog) < 100
            assert received == Joined(tuple(log.lines))
            assert slow.rejoins == 1
            await log.write(b"after")
            assert await slow.receive() == await fast.receive() == b"after"


@pytest.mark.parametrize("seed", range(3))
async def test_a_join_during_sends_gets_each_line_once_from_its_snapshot_or_its_messages(seed: int) -> None:
    """Two writers, a slow reader that makes sends wait, and joins at random moments."""
    chooser = random.Random(seed)
    log = Log(cut_after=5)
    views: list[list[bytes]] = []
    with anyio.fail_after(20):
        async with (
            a_session_over("mux-inproc", Settings(outbox=3000)) as sessions,
            Topics.running(sessions.listener, [log.topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as slow,
        ):
            async with anyio.create_task_group() as tasks:

                async def read_slowly() -> None:
                    while True:
                        await slow.receive()
                        await anyio.sleep(0.001)

                async def write(tag: bytes) -> None:
                    for number in range(200):
                        await log.write(b"%s %d" % (tag, number))
                        if chooser.random() < 0.2:
                            await anyio.lowlevel.checkpoint()

                async def join(delay: float) -> None:
                    await anyio.sleep(delay)
                    async with topics.subscribe("log") as subscription:
                        joined = await subscription.receive()
                        assert isinstance(joined, Joined)
                        view = list(joined.parts)
                        while not view or view[-1] != b"end":
                            received = await subscription.receive()
                            assert not isinstance(received, Joined)
                            view.append(received)
                    views.append(view)

                tasks.start_soon(read_slowly)
                async with anyio.create_task_group() as joins:
                    for _ in range(20):
                        joins.start_soon(join, chooser.uniform(0, 0.2))
                    async with anyio.create_task_group() as writers:
                        writers.start_soon(write, b"a")
                        writers.start_soon(write, b"b")
                    await log.write(b"end")
                tasks.cancel_scope.cancel()
    assert log.topic.cuts == 0
    assert len(views) == 20
    for view in views:
        assert view == log.lines


async def test_a_lossy_subscriber_gets_the_newest_messages_and_counts_what_dropped(carrier: str) -> None:
    """10 MB: more than any carrier buffers on an attached lane, such as SSH's 2 MB window."""
    count, padding = 1000, b"." * 10_000
    sound = LossyTopic("sound", outbox=40_000)
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Topics.running(sessions.listener, [sound]),
            Topics.running(sessions.dialer) as topics,
        ):
            async with topics.subscribe_lossy("sound") as subscription:
                await sound.subscribers.wait(1)
                (served,) = sound.subscribers
                for number in range(count):
                    await sound.send(b"%d " % (number,) + padding)
                assert served.outbox.size <= 40_000
                got: list[int] = []
                while not got or got[-1] != count - 1:
                    got.append(int((await subscription.receive()).split()[0]))
                assert got == sorted(got)
                assert served.dropped > 0
                assert len(got) + subscription.missed == count
            await leave_nothing_behind(sessions)
            assert not sound.subscribers


async def test_an_ordered_message_over_a_subscriber_s_message_limit_fails_the_send_and_sends_nothing() -> None:
    topic = Topic("log")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(message_limit=1000)) as sessions,
            Topics.running(sessions.listener, [topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as subscription,
        ):
            assert await subscription.receive() == Joined(())
            with pytest.raises(ValueError, match="over the peer's limit"):
                await topic.send(b"x" * 2000)
            await topic.send(b"small")
            assert await subscription.receive() == b"small"


async def test_a_snapshot_part_over_the_subscriber_s_message_limit_refuses_the_join() -> None:
    topic = Topic("log", lambda: [b"fits", b"x" * 2000])
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(message_limit=1000)) as sessions,
            Topics.running(sessions.listener, [topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as subscription,
        ):
            with pytest.raises(JoinRefused, match="over the peer's limit"):
                await subscription.receive()
            assert topic.refused == 1
            assert not topic.subscribers


async def test_a_snapshot_larger_than_the_outbox_arrives_whole_and_the_live_messages_follow() -> None:
    """The snapshot enters the outbox past its room; the subscriber reads it at its own pace and is not cut."""
    parts = [b"%d " % (number,) + b"x" * 1000 for number in range(200)]
    topic = Topic("log", lambda: parts, cut_after=0.5)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(outbox=10_000)) as sessions,
            Topics.running(sessions.listener, [topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as subscription,
        ):
            await topic.subscribers.wait(1)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(topic.send, b"live")
                assert await subscription.receive() == Joined(tuple(parts))
                assert await subscription.receive() == b"live"
            assert topic.cuts == 0
            assert subscription.rejoins == 0


async def test_a_subscriber_that_reads_slowly_but_steadily_is_not_cut() -> None:
    """A read every 0.1 s, under `cut_after`; the big message waits for four of them, well over it."""
    topic = Topic("log", cut_after=0.2)
    lines = [b"%d " % (number,) + b"x" * 1000 for number in range(4)]
    big = b"x" * 4000
    with anyio.fail_after(20):
        async with (
            a_session_over("mux-inproc", Settings(outbox=5_000, ack_delay=0)) as sessions,
            Topics.running(sessions.listener, [topic]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe("log") as subscription,
        ):
            assert await subscription.receive() == Joined(())
            for line in lines:
                await topic.send(line)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(topic.send, big)
                for line in lines:
                    await anyio.sleep(0.1)
                    assert await subscription.receive() == line
                assert await subscription.receive() == big
            assert topic.cuts == 0
            assert subscription.rejoins == 0


async def test_a_keyed_subscriber_gets_every_value_then_each_change(carrier: str) -> None:
    sizes = KeyedTopic("sizes")
    await sizes.put("window 1", b"80x24")
    await sizes.put("window 2", b"120x40")
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Topics.running(sessions.listener, [sizes]),
            Topics.running(sessions.dialer) as topics,
        ):
            async with topics.subscribe_keyed("sizes") as subscription:
                assert sorted(await updates(subscription, 2)) == [
                    Update("window 1", b"80x24"),
                    Update("window 2", b"120x40"),
                ]
                await sizes.put("window 1", b"100x30")
                await sizes.remove("window 2")
                assert await updates(subscription, 2) == [Update("window 1", b"100x30"), Update("window 2", None)]
            await leave_nothing_behind(sessions)
            assert not sizes.subscribers


async def test_one_topic_serves_many_sessions_and_a_lost_one_costs_the_others_nothing() -> None:
    focus = KeyedTopic("focus")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as first,
            a_session_over("mux-inproc") as second,
            Topics.running(first.listener, [focus]),
            Topics.running(second.listener, [focus]),
            Topics.running(first.dialer) as first_topics,
            Topics.running(second.dialer) as second_topics,
            first_topics.subscribe_keyed("focus") as first_subscription,
            second_topics.subscribe_keyed("focus") as second_subscription,
        ):
            await focus.put("pane", b"1")
            assert await first_subscription.receive() == await second_subscription.receive() == Update("pane", b"1")
            await close(first.dialer)
            while first.listener.failure is None:
                await first.listener._changed.wait()
            await focus.put("pane", b"2")
            assert await second_subscription.receive() == Update("pane", b"2")
            assert len(focus.subscribers) == 1


async def test_a_subscription_to_a_topic_nobody_publishes_waits() -> None:
    """Nor does a keyed subscription find a topic of that name with another kind: it waits too."""
    known = KeyedTopic("known")
    await known.put("key", b"value")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Topics.running(sessions.listener, [known]),
            Topics.running(sessions.dialer) as topics,
        ):
            async with (
                topics.subscribe_keyed("unknown") as unknown,
                topics.subscribe_keyed("known") as subscription,
            ):
                assert await subscription.receive() == Update("key", b"value")
                with anyio.move_on_after(0.1) as waited:
                    await unknown.receive()
                assert waited.cancelled_caught
            await leave_nothing_behind(sessions)


async def test_a_value_over_a_subscriber_s_message_limit_fails_the_put_and_changes_nothing() -> None:
    sizes = KeyedTopic("sizes")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(message_limit=1000)) as sessions,
            Topics.running(sessions.listener, [sizes]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe_keyed("sizes") as subscription,
        ):
            await sizes.put("small", b"x")
            assert await subscription.receive() == Update("small", b"x")
            with pytest.raises(ValueError, match="over the peer's limit"):
                await sizes.put("big", b"x" * 2000)
            assert sizes.values == {"small": b"x"}
            await sizes.put("small", b"y")
            assert await subscription.receive() == Update("small", b"y")


async def test_a_keyed_subscriber_gets_the_newest_values_across_a_lost_carrier() -> None:
    sizes = KeyedTopic("sizes")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Topics.running(sessions.listener, [sizes]),
            Topics.running(sessions.dialer) as topics,
            topics.subscribe_keyed("sizes") as subscription,
        ):
            await sizes.put("window", b"0")
            assert await subscription.receive() == Update("window", b"0")
            await sessions.cut()
            for number in range(1, 50):
                await sizes.put("window", b"%d" % (number,))
            await sessions.dialer.wait_for_carrier(2)
            update = await subscription.receive()
            while update.value != b"49":
                update = await subscription.receive()
