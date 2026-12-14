"""What a topic promises: the current value at join, each change after, and one subscriber costs the others nothing."""

from __future__ import annotations

import anyio
import pytest
from test_rpc import close, leave_nothing_behind
from test_session import a_session_over

from pywire.session import Settings, Update
from pywire.topics import KeyedSubscription, KeyedTopic, Topics


async def updates(subscription: KeyedSubscription, count: int) -> list[Update]:
    return [await subscription.receive() for _ in range(count)]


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
            assert sizes._subscribers == set()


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
            assert len(focus._subscribers) == 1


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
