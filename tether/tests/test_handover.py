"""What a handover promises: a successor serves each session on, and no message is lost or repeated."""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import anyio.abc
import msgspec
import pytest

from tether.carrier import Carrier
from tether.inproc import Faults, pipe
from tether.mux import Mux, Side
from tether.rpc import Calls, CallUnanswered
from tether.session import (
    Channel,
    HandedOver,
    Handover,
    KeyedChannel,
    LossyChannel,
    Session,
    SessionLost,
    SessionServer,
    Settings,
    Update,
    read_handover,
)
from tether.signal import Signal
from tether.topics import Joined, KeyedTopic, Topic, Topics


class Succession:
    """Servers one after another, each taking the sessions of the one before, and a dialer that follows."""

    def __init__(self, settings: Settings, tasks: anyio.abc.TaskGroup) -> None:
        self.settings = settings
        self.tasks = tasks
        self.links: list[Faults] = []
        self.dialed = Signal()
        self.server: SessionServer
        self._stop = anyio.Event()

    async def start(self, handover: bytes | None = None) -> SessionServer:
        self.server, self._stop = await self.tasks.start(self._generation, handover)
        return self.server

    async def hand_over(self) -> SessionServer:
        handover = self.server.hand_over()
        stop = self._stop
        await self.start(handover)
        stop.set()
        return self.server

    async def _generation(self, handover: bytes | None, *, task_status: anyio.abc.TaskStatus) -> None:
        stop = anyio.Event()
        async with SessionServer.running(self.settings, handover) as server:
            task_status.started((server, stop))
            await stop.wait()

    @asynccontextmanager
    async def redial(self, _session: str) -> AsyncIterator[Carrier]:
        near, far, faults = pipe()
        self.links.append(faults)
        self.tasks.start_soon(_serve, self.server, far)
        self.dialed.fire()
        async with Mux.over(near, Side.DIALER) as mux:
            yield mux


async def _serve(server: SessionServer, far: anyio.abc.ByteStream) -> None:
    async with Mux.over(far, Side.LISTENER) as mux:
        await server.serve(mux)


@asynccontextmanager
async def a_succession(settings: Settings | None = None) -> AsyncIterator[tuple[Succession, Session]]:
    async with anyio.create_task_group() as tasks:
        succession = Succession(settings or Settings(), tasks)
        await succession.start()
        async with Session.dialing(succession.redial, succession.settings) as dialer:
            yield succession, dialer
        tasks.cancel_scope.cancel()


def ordered(channel: object) -> Channel:
    assert isinstance(channel, Channel)
    return channel


async def read_all(channel: Channel) -> list[bytes]:
    got = []
    while True:
        try:
            got.append(await channel.receive())
        except anyio.EndOfStream:
            return got


def expected(count: int, start: int = 0) -> list[bytes]:
    return [b"%d" % (number,) for number in range(start, start + count)]


async def test_ordered_channels_lose_and_repeat_nothing_across_handovers() -> None:
    """Each handover holds messages the peer sent and the listener had not read, and ones the peer had not read."""
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            up = await dialer.open("up")
            listener = await succession.server.accept()
            down = await listener.open("down")
            far_up, near_down = ordered(await listener.accept()), ordered(await dialer.accept())
            got_up: list[bytes] = []
            got_down: list[bytes] = []
            for generation in range(3):
                for message in expected(10, 10 * generation):
                    await up.send(message)
                    await down.send(message)
                for _ in range(5):
                    got_up.append(await far_up.receive())
                listener = (await succession.hand_over()).sessions[dialer.ident]
                far_up, down = ordered(listener.channels[far_up.key]), ordered(listener.channels[down.key])
                for _ in range(5):
                    got_up.append(await far_up.receive())
                for _ in range(10):
                    got_down.append(await near_down.receive())
            await up.aclose()
            await down.aclose()
            assert await read_all(far_up) == []
            assert await read_all(near_down) == []
            assert (got_up, got_down) == (expected(30), expected(30))
            assert dialer.failure is None


@pytest.mark.parametrize("seed", range(3))
async def test_every_message_arrives_once_and_in_order_across_handovers_and_cuts(seed: int) -> None:
    rng = random.Random(seed)
    count = 200
    with anyio.fail_after(20):
        async with a_succession() as (succession, dialer), anyio.create_task_group() as tasks:
            up = await dialer.open("up")
            listener = await succession.server.accept()
            down = await listener.open("down")
            far_up, near_down = ordered(await listener.accept()), ordered(await dialer.accept())
            got_down: list[bytes] = []

            async def send_up() -> None:
                for message in expected(count):
                    await up.send(message)
                await up.aclose()

            async def read_down() -> None:
                got_down.extend(await read_all(near_down))

            tasks.start_soon(send_up)
            tasks.start_soon(read_down)
            got_up: list[bytes] = []
            sent = 0
            while len(got_up) < count or sent < count:
                action = rng.choice(["read", "send", "send", "read", "hand over", "cut"])
                if action == "read" and len(got_up) < count:
                    for _ in range(min(rng.randint(1, 30), count - len(got_up))):
                        got_up.append(await far_up.receive())
                elif action == "send" and sent < count:
                    batch = min(rng.randint(1, 30), count - sent)
                    for message in expected(batch, sent):
                        await down.send(message)
                    sent += batch
                elif action == "hand over":
                    listener = (await succession.hand_over()).sessions[dialer.ident]
                    far_up, down = ordered(listener.channels[far_up.key]), ordered(listener.channels[down.key])
                elif action == "cut":
                    succession.links[-1].cut()
            await down.aclose()
            assert await read_all(far_up) == []
        assert (got_up, got_down) == (expected(count), expected(count))


async def test_a_keyed_channel_gives_the_newest_value_of_each_key_across_a_handover() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            listener = await succession.server.accept()
            state = await listener.open_keyed("state")
            near = await dialer.accept()
            assert isinstance(near, KeyedChannel)
            for value in range(5):
                await state.put("a", b"%d" % (value,))
                await state.put("b", b"%d" % (value,))
            listener = (await succession.hand_over()).sessions[dialer.ident]
            state = listener.channels[state.key]
            assert isinstance(state, KeyedChannel)
            await state.put("b", b"after")
            await state.remove("a")
            await state.aclose()
            seen: dict[str, list[bytes | None]] = {"a": [], "b": []}
            while True:
                try:
                    update: Update = await near.receive()
                except anyio.EndOfStream:
                    break
                seen[update.key].append(update.value)
            assert seen["a"][-1] is None
            assert seen["b"][-1] == b"after"
            for values in seen.values():
                numbers = [int(value) for value in values if value not in (None, b"after")]
                assert numbers == sorted(set(numbers))


async def test_a_lossy_channel_counts_what_a_handover_cost_and_still_ends() -> None:
    count = 20
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            audio = await dialer.open_lossy("audio", outbox=1 << 20)
            listener = await succession.server.accept()
            far = await listener.accept()
            assert isinstance(far, LossyChannel)
            for message in expected(count):
                await audio.send(message)
            got = [await far.receive() for _ in range(5)]
            listener = (await succession.hand_over()).sessions[dialer.ident]
            far = ordered(listener.channels[far.key])
            await audio.aclose()
            got += await read_all(far)
            numbers = [int(message) for message in got]
            assert numbers == sorted(set(numbers))
            assert len(got) + far.missed + audio.dropped == count


async def test_a_lossy_channel_hands_over_what_it_had_not_written_and_its_drops() -> None:
    """A stalled carrier keeps the listener's newest messages in the outbox, and drops the rest there."""
    # Past what the pipe and the lane's window hold, so the outbox fills.
    count, size = 400, 1000
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            listener = await succession.server.accept()
            audio = await listener.open_lossy("audio", outbox=10 * size)
            near = await dialer.accept()
            assert isinstance(near, LossyChannel)
            stalled = succession.links[-1]
            stalled.stall()
            for number in range(count):
                await audio.send(b"%d " % (number,) + bytes(size))
            assert audio.dropped > 0
            listener = (await succession.hand_over()).sessions[dialer.ident]
            stalled.cut()
            audio = listener.channels[audio.key]
            assert isinstance(audio, LossyChannel)
            held = len(audio.outbox.entries)
            assert held > 0
            await audio.aclose()
            numbers = [int(message.split()[0]) for message in await read_all(near)]
            assert numbers == sorted(set(numbers))
            assert numbers[-held:] == list(range(count - held, count))
            assert len(numbers) + near.missed == count
            assert audio.dropped + len(numbers) <= count


async def test_a_receive_waiting_at_the_handover_fails_and_its_message_goes_to_the_successor() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer), anyio.create_task_group() as tasks:
            near = await dialer.open("c")
            listener = await succession.server.accept()
            await near.send(b"first")
            far = ordered(await listener.accept())
            assert await far.receive() == b"first"
            failed = anyio.Event()

            async def wait_in_receive() -> None:
                with pytest.raises(HandedOver):
                    await far.receive()
                failed.set()

            tasks.start_soon(wait_in_receive)
            await anyio.wait_all_tasks_blocked()
            listener = (await succession.hand_over()).sessions[dialer.ident]
            await failed.wait()
            await near.send(b"second")
            await near.aclose()
            assert await read_all(ordered(listener.channels[far.key])) == [b"second"]


async def test_a_session_and_a_channel_never_accepted_arrive_through_the_successors_accept() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            near = await dialer.open("c")
            await near.send(b"x")
            await dialer.wait_for_carrier()
            await anyio.wait_all_tasks_blocked()
            assert dialer.ident in succession.server.sessions
            server = await succession.hand_over()
            listener = await server.accept()
            assert listener.ident == dialer.ident
            far = ordered(await listener.accept())
            assert (far.label, await far.receive()) == ("c", b"x")


async def test_a_channel_opened_after_a_handover_takes_a_key_of_its_own() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            listener = await succession.server.accept()
            before = await listener.open("before")
            await before.send(b"1")
            listener = (await succession.hand_over()).sessions[dialer.ident]
            after = await listener.open("after")
            await after.send(b"2")
            assert after.key != before.key
            first, second = ordered(await dialer.accept()), ordered(await dialer.accept())
            assert [(first.label, await first.receive()), (second.label, await second.receive())] == [
                ("before", b"1"),
                ("after", b"2"),
            ]


async def test_a_server_that_handed_over_answers_no_dialer() -> None:
    """A dialer that reaches it hears nothing, tries again, and keeps its session for the successor."""
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            near = await dialer.open("c")
            listener = await succession.server.accept()
            far = ordered(await listener.accept())
            handover = succession.server.hand_over()
            for _ in range(2):
                await succession.dialed.wait()
            assert dialer.failure is None
            server = await succession.start(handover)
            await near.send(b"x")
            assert await ordered(server.sessions[dialer.ident].channels[far.key]).receive() == b"x"


#: A dialer that gives up soon, and a successor that starts later than that.
SHORT = Settings(linger=0.3, hello_timeout=0.2, handover_wait=5.0)
SLOW_START = 1.0


@pytest.mark.parametrize("announced", [True, False])
async def test_a_dialer_told_of_a_handover_waits_past_its_linger_for_a_slow_successor(announced: bool) -> None:
    """With `announce_handover` the session waits for the successor; without it, the dialer's linger ends it."""
    with anyio.fail_after(10):
        async with a_succession(SHORT) as (succession, dialer):
            near = await dialer.open("c")
            listener = await succession.server.accept()
            far = ordered(await listener.accept())
            if announced:
                await succession.server.announce_handover()
            handover = succession.server.hand_over()
            await anyio.sleep(SLOW_START)
            if not announced:
                assert isinstance(dialer.failure, SessionLost)
                return
            assert dialer.failure is None
            server = await succession.start(handover)
            await near.send(b"x")
            assert await ordered(server.sessions[dialer.ident].channels[far.key]).receive() == b"x"


async def test_a_handed_over_session_whose_dialer_stays_away_expires() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            await succession.server.accept()
            handover = succession.server.hand_over()
        async with SessionServer.running(Settings(linger=0.2, handover_wait=0.2), handover) as server:
            session = server.sessions[dialer.ident]
            with pytest.raises(SessionLost, match="stayed away"):
                await session.accept()
            assert not server.sessions


async def test_a_call_in_flight_at_a_handover_ends_unanswered() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer), Calls.running(dialer) as calls:
            listener = await succession.server.accept()
            entered = anyio.Event()

            async def park(_payload: bytes) -> bytes:
                entered.set()
                await anyio.sleep_forever()
                raise AssertionError

            async with anyio.create_task_group() as tasks, Calls.running(listener, {"park": park}):

                async def call() -> None:
                    with pytest.raises(CallUnanswered):
                        await calls.call("park", b"")

                tasks.start_soon(call)
                await entered.wait()
                await succession.hand_over()


async def test_an_ordered_subscription_rejoins_the_successors_topic() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer), Topics.running(dialer) as topics:
            listener = await succession.server.accept()
            async with Topics.running(listener, [Topic("t", lambda: [b"before"])]):
                async with topics.subscribe("t") as subscription:
                    assert await subscription.receive() == Joined((b"before",))
                    listener = (await succession.hand_over()).sessions[dialer.ident]
                    async with Topics.running(listener, [Topic("t", lambda: [b"after"])]):
                        assert await subscription.receive() == Joined((b"after",))
                        assert subscription.rejoins == 1


async def test_a_keyed_subscription_ends_at_a_handover() -> None:
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer), Topics.running(dialer) as topics:
            listener = await succession.server.accept()
            sizes = KeyedTopic("sizes")
            await sizes.put("a", b"1")
            async with Topics.running(listener, [sizes]), topics.subscribe_keyed("sizes") as subscription:
                assert await subscription.receive() == Update("a", b"1")
                await succession.hand_over()
                with pytest.raises(anyio.EndOfStream):
                    await subscription.receive()


async def test_a_freeze_changes_nothing_and_reads_as_the_handover_would() -> None:
    """The check before an exec: the successor's build reads what the server here would hand over."""
    with anyio.fail_after(10):
        async with a_succession() as (succession, dialer):
            near = await dialer.open("c")
            listener = await succession.server.accept()
            far = ordered(await listener.accept())
            await near.send(b"x")
            frozen = read_handover(succession.server.freeze())
            assert [session.ident for session in frozen.sessions] == [dialer.ident]
            assert [channel.key for channel in frozen.sessions[0].channels] == [far.key]
            assert await far.receive() == b"x"
            assert listener.failure is None


async def test_a_handover_of_another_version_is_refused() -> None:
    with pytest.raises(ValueError, match="version 99"):
        async with SessionServer.running(handover=msgspec.msgpack.encode(Handover(99, []))):
            pass
    with pytest.raises(ValueError, match="does not decode"):
        read_handover(b"not a handover")
