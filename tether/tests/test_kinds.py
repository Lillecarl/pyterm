"""What each kind of channel does when its peer is slow, and when a carrier goes."""

from __future__ import annotations

import random

import anyio
import pytest
from test_session import a_session_over, read_all

from tether.session import Channel, KeyedChannel, LossyChannel, Settings, Update


async def read_updates(channel: KeyedChannel) -> list[Update]:
    got = []
    while True:
        try:
            got.append(await channel.receive())
        except anyio.EndOfStream:
            return got


def numbers(got: list[bytes]) -> list[int]:
    return [int(message.split(b" ")[0]) for message in got]


async def test_a_keyed_channel_delivers_the_newest_value_of_each_key(carrier: str) -> None:
    """Puts far faster than anyone reads never wait, and each key's last value arrives."""
    keys, rounds, padding = ["a", "b", "c"], 300, b"." * 4000
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            near = await sessions.dialer.open_keyed("sizes")
            for number in range(rounds):
                for key in keys:
                    await near.put(key, b"%d " % (number,) + padding)
            await near.put("gone", b"soon")
            await near.remove("gone")
            assert len(near.outbox.entries) <= len(keys) + 1
            await near.aclose()
            far = await sessions.listener.accept()
            assert isinstance(far, KeyedChannel)
            got = await read_updates(far)
            assert len(got) < rounds * len(keys)
            last: dict[str, int | None] = {}
            for key, value in got:
                number = None if value is None else numbers([value])[0]
                if number is not None and last.get(key) is not None:
                    assert number > (last[key] or 0), key
                last[key] = number
            assert last == {**dict.fromkeys(keys, rounds - 1), "gone": None}
            await far.aclose()
            assert await read_updates(near) == []
            await sessions.dialer.wait_idle()
            await sessions.listener.wait_idle()


async def test_a_keyed_channel_carries_puts_both_ways(carrier: str) -> None:
    """The end that accepted puts too, and each end receives the other's values."""
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            near = await sessions.dialer.open_keyed("tree")
            await near.put("tree", b"one")
            far = await sessions.listener.accept()
            assert isinstance(far, KeyedChannel)
            assert await far.receive() == Update("tree", b"one")
            await far.put("sizes", b"two")
            assert await near.receive() == Update("sizes", b"two")
            await near.aclose()
            await far.aclose()
            assert await read_updates(far) == []
            assert await read_updates(near) == []


@pytest.mark.parametrize("seed", range(3))
async def test_a_keyed_channel_ends_on_the_newest_values_across_cuts(seed: int) -> None:
    chooser = random.Random(seed)
    keys, rounds = [str(key) for key in range(5)], 300
    with anyio.fail_after(20):
        async with a_session_over("mux-inproc") as sessions:
            near = await sessions.dialer.open_keyed("state")
            async with anyio.create_task_group() as tasks:

                async def put() -> None:
                    for number in range(rounds):
                        for key in keys:
                            await near.put(key, b"%d" % (number,))
                        await anyio.sleep(chooser.uniform(0, 0.001))
                    await near.aclose()

                async def cutter() -> None:
                    for _ in range(5):
                        await anyio.sleep(chooser.uniform(0.005, 0.03))
                        await sessions.cut()

                tasks.start_soon(put)
                tasks.start_soon(cutter)
                far = await sessions.listener.accept()
                assert isinstance(far, KeyedChannel)
                last = dict(await read_updates(far))
            assert last == {key: b"%d" % (rounds - 1,) for key in keys}
            assert sessions.dialer.carriers > 1


async def test_a_lossy_channel_drops_its_oldest_and_counts_each_drop(carrier: str) -> None:
    count, padding = 2000, b"." * 1000
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            near = await sessions.dialer.open_lossy("sound", outbox=4096)
            for number in range(count):
                await near.send(b"%d " % (number,) + padding)
            assert near.outbox.size <= 4096
            await near.aclose()
            far = await sessions.listener.accept()
            assert isinstance(far, LossyChannel)
            got = numbers(await read_all(far))
            assert got == sorted(got)
            assert got[-1] == count - 1
            assert near.dropped > 0
            assert far.missed == near.dropped
            assert len(got) + far.missed == count
            await far.aclose()
            assert await read_all(near) == []
            await sessions.dialer.wait_idle()
            await sessions.listener.wait_idle()


async def test_a_lossy_channel_carries_both_ways_and_the_acceptor_holds_its_own_outbox(carrier: str) -> None:
    count, padding = 2000, b"." * 1000
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            near = await sessions.dialer.open_lossy("sound", outbox=4096)
            await near.send(b"hello")
            far = await sessions.listener.accept()
            assert isinstance(far, LossyChannel)
            far.hold(4096)
            assert far.outbox.limit == 4096
            assert await far.receive() == b"hello"
            for number in range(count):
                await far.send(b"%d " % (number,) + padding)
                assert far.outbox.size <= 4096
            await far.aclose()
            got = numbers(await read_all(near))
            assert got[-1] == count - 1
            assert len(got) + near.missed == count
            await near.aclose()
            assert await read_all(far) == []


async def test_a_lossy_message_does_not_wait_behind_a_large_ordered_one(carrier: str) -> None:
    """Sound beside a window pane's frame: the small message arrives before the large one has."""
    big = b"x" * (8 << 20)
    with anyio.fail_after(20):
        async with a_session_over(carrier) as sessions:
            frames = await sessions.dialer.open("frames")
            sound = await sessions.dialer.open_lossy("sound", outbox=4096)
            accepted = {channel.label: channel for channel in [await sessions.listener.accept() for _ in range(2)]}
            far_frames, far_sound = accepted["frames"], accepted["sound"]
            assert isinstance(far_frames, Channel) and isinstance(far_sound, LossyChannel)
            arrived: list[str] = []

            async def read_frame() -> None:
                assert await far_frames.receive() == big
                arrived.append("frame")

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(read_frame)
                await frames.send(big)
                await sound.send(b"beep")
                assert await far_sound.receive() == b"beep"
                arrived.append("sound")
            assert arrived == ["sound", "frame"]


@pytest.mark.parametrize("seed", range(3))
async def test_a_lossy_channel_counts_what_a_lost_carrier_took(seed: int) -> None:
    """Messages written to a carrier that then fails are not sent again; the receiver counts them missed."""
    chooser = random.Random(seed)
    count = 3000
    with anyio.fail_after(20):
        async with a_session_over("mux-inproc") as sessions:
            near = await sessions.dialer.open_lossy("sound", outbox=8192)
            async with anyio.create_task_group() as tasks:

                async def send() -> None:
                    for number in range(count):
                        await near.send(b"%d " % (number,) + b"." * 100)
                        if number % 50 == 0:
                            await anyio.sleep(0.001)
                    await near.aclose()

                async def cutter() -> None:
                    for _ in range(5):
                        await anyio.sleep(chooser.uniform(0.005, 0.03))
                        await sessions.cut()

                tasks.start_soon(send)
                tasks.start_soon(cutter)
                far = await sessions.listener.accept()
                got = numbers(await read_all(far))
            assert got == sorted(got)
            assert got[-1] == count - 1
            assert len(got) + far.missed == count
            assert far.missed >= near.dropped
            assert sessions.dialer.carriers > 1


async def test_writable_paces_an_ordered_sender_by_the_lane_not_the_outbox(carrier: str) -> None:
    """With nobody reading, a sender that waits for `writable` queues far less than its outbox holds."""
    settings = Settings(outbox=16 << 20)
    message = b"x" * 10_000
    with anyio.fail_after(10):
        async with a_session_over(carrier, settings) as sessions:
            near: Channel = await sessions.dialer.open("frames")
            sent = 0
            with anyio.move_on_after(0.2):
                while True:
                    await near.writable()
                    await near.send(message)
                    sent += 1
            assert 0 < sent * len(message) < settings.outbox // 4
            far = await sessions.listener.accept()
            assert isinstance(far, Channel)
            for _ in range(sent):
                assert await far.receive() == message


async def test_unwritten_is_what_writable_waits_for(carrier: str) -> None:
    message, count = b"x" * 10_000, 200
    with anyio.fail_after(10):
        async with a_session_over(carrier, Settings(outbox=16 << 20)) as sessions:
            near: Channel = await sessions.dialer.open("frames")
            for _ in range(count):
                assert near.send_nowait(message)
            assert near.unwritten >= count * len(message)
            far = await sessions.listener.accept()
            assert isinstance(far, Channel)
            for _ in range(count):
                assert await far.receive() == message
            await near.writable()
            assert near.unwritten == 0


async def test_send_nowait_refuses_past_the_outbox_and_close_ends_at_once(carrier: str) -> None:
    message = b"x" * 10_000
    with anyio.fail_after(10):
        async with a_session_over(carrier, Settings(outbox=15_000)) as sessions:
            near: Channel = await sessions.dialer.open("frames")
            assert near.send_nowait(message)
            assert not near.send_nowait(message)
            near.close()
            with pytest.raises(anyio.ClosedResourceError):
                near.send_nowait(message)
            far = await sessions.listener.accept()
            assert isinstance(far, Channel)
            assert await read_all(far) == [message]
