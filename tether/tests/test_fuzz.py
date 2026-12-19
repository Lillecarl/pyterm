"""Channels and calls at random moments from both sides, while either side cuts the carrier."""

from __future__ import annotations

import contextlib
import random
from collections import Counter

import anyio
import anyio.abc
import pytest
from test_handover import a_succession, ordered
from test_kinds import numbers, read_updates
from test_rpc import leave_nothing_behind
from test_session import Sessions, a_session_over, expected, numbered, read_all

from tether.rpc import Calls
from tether.session import Channel, KeyedChannel, LossyChannel, Session, SessionLost, SessionServer

FUZZED = ["mux-inproc", "mux-unix", "mux-tcp", "sockets-unix"]
COUNT, KEYS, ROUNDS = 400, ["a", "b", "c"], 200

type Any3 = Channel | KeyedChannel | LossyChannel


async def keyed(channel: KeyedChannel, chooser: random.Random) -> None:
    for number in range(ROUNDS):
        for key in KEYS:
            await channel.put(key, b"%d" % (number,))
        if chooser.random() < 0.1:
            await anyio.sleep(0)
    await channel.aclose()


async def lossy(channel: LossyChannel) -> None:
    for number in range(COUNT):
        await channel.send(b"%d " % (number,) + b"." * 200)
        if number % 40 == 0:
            await anyio.sleep(0.0005)
    await channel.aclose()


def described(channel: Any3) -> str:
    """What a test that hangs needs to know of *channel*."""
    return "%s %s %r wanted=%d sent=%d next=%d low=%d entries=%s lane=%s ending=%s ended=%s done=%s accepted=%s" % (
        type(channel).__name__,
        channel.key,
        channel.label,
        channel.wanted,
        channel._sent,
        channel.outbox.next_number,
        channel.outbox.low,
        sorted(channel.outbox.entries)[:5],
        channel._lane is not None,
        channel._ending,
        channel._ended,
        channel._done,
        channel.accepted,
    )


def dump_sessions(sessions: Sessions) -> None:
    for side, session in (("dialer", sessions.dialer), ("listener", sessions.listener)):
        print(
            "DUMP %s carriers=%d failure=%r finished=%r abandoned=%d"
            % (side, session.carriers, session.failure, sorted(session._finished), len(session._abandoned))
        )
        for channel in session.channels.values():
            print("DUMP %s %s" % (side, described(channel)))


class Run:
    def __init__(self, sessions: Sessions, chooser: random.Random) -> None:
        self.sessions = sessions
        self.chooser = chooser
        self.seen: dict[str, Any3] = {}
        self.ordered: dict[str, list[bytes]] = {}
        self.kept: dict[str, dict[str, bytes | None]] = {}
        self.lost: dict[str, tuple[list[int], int]] = {}

    def dump(self) -> None:
        for name, channel in self.seen.items():
            done = name in self.ordered or name in self.kept or name in self.lost
            print("DUMP", name, "read" if done else "UNREAD", described(channel))
        dump_sessions(self.sessions)

    async def read(self, channel: Any3, where: str) -> None:
        name = f"{where}:{channel.label}"
        self.seen[name] = channel
        if isinstance(channel, KeyedChannel):
            self.kept[name] = dict(await read_updates(channel))
        elif isinstance(channel, LossyChannel):
            self.lost[name] = (numbers(await read_all(channel)), channel.missed)
        else:
            self.ordered[name] = await read_all(channel)

    async def write(self, channel: Any3) -> None:
        if isinstance(channel, KeyedChannel):
            await keyed(channel, self.chooser)
        elif isinstance(channel, LossyChannel):
            await lossy(channel)
        else:
            await numbered(channel, COUNT)

    async def open_one(self, tasks: anyio.abc.TaskGroup, opener: Session, kind: int, label: str) -> None:
        if kind == 0:
            channel: Any3 = await opener.open(label)
        elif kind == 1:
            channel = await opener.open_keyed(label)
        else:
            channel = await opener.open_lossy(label, outbox=8192)
        tasks.start_soon(self.write, channel)
        tasks.start_soon(self.read, channel, "opener")

    async def accept_all(self, tasks: anyio.abc.TaskGroup, acceptor: Session, count: int) -> None:
        for _ in range(count):
            channel = await acceptor.accept()
            tasks.start_soon(self.write, channel)
            tasks.start_soon(self.read, channel, "acceptor")

    async def cutter(self) -> None:
        for _ in range(6):
            await anyio.sleep(self.chooser.uniform(0.002, 0.03))
            await self.sessions.cut(self.chooser.choice(["dialer", "listener"]))

    async def run(self, plan: list[tuple[str, int, str]]) -> None:
        by_side = {side: sum(1 for opener, _, _ in plan if opener == side) for side in ("dialer", "listener")}
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self.accept_all, tasks, self.sessions.listener, by_side["dialer"])
            tasks.start_soon(self.accept_all, tasks, self.sessions.dialer, by_side["listener"])
            tasks.start_soon(self.cutter)
            for side, kind, label in plan:
                await anyio.sleep(self.chooser.uniform(0, 0.01))
                opener = self.sessions.dialer if side == "dialer" else self.sessions.listener
                await self.open_one(tasks, opener, kind, label)


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("carrier", FUZZED)
async def test_every_kind_of_channel_survives_cuts_from_either_side(carrier: str, seed: int) -> None:
    chooser = random.Random(seed)
    plan = [(chooser.choice(["dialer", "listener"]), index % 3, f"c{index}") for index in range(9)]
    with anyio.fail_after(30):
        async with a_session_over(carrier) as sessions:
            await sessions.dialer.wait_for_carrier()
            run = Run(sessions, chooser)
            with anyio.move_on_after(20) as stuck:
                await run.run(plan)
            if stuck.cancelled_caught:
                run.dump()
                pytest.fail("stuck")
            for name, got in run.ordered.items():
                assert got == expected(COUNT), name
            for name, values in run.kept.items():
                assert values == {key: b"%d" % (ROUNDS - 1,) for key in KEYS}, name
            for name, (got, missed) in run.lost.items():
                assert got == sorted(got), name
                assert len(set(got)) == len(got), name
                # The newest may have gone to a carrier that then failed: missed, not resent.
                assert len(got) + missed == COUNT, name
            assert len(run.ordered) + len(run.kept) + len(run.lost) == 2 * len(plan)
            assert sessions.dialer.carriers > 1
            await sessions.dialer.wait_idle()
            await sessions.listener.wait_idle()


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("carrier", FUZZED)
async def test_calls_both_ways_run_each_handler_at_most_once_across_cuts(carrier: str, seed: int) -> None:
    """Every call that is not cancelled returns its own answer, and its handler ran exactly once."""
    chooser = random.Random(seed)
    runs: Counter[bytes] = Counter()

    async def handler(payload: bytes) -> bytes:
        runs[payload] += 1
        await anyio.sleep(chooser.uniform(0, 0.005))
        return payload[::-1]

    answered: set[bytes] = set()
    with anyio.fail_after(30):
        async with (
            a_session_over(carrier) as sessions,
            Calls.running(sessions.listener, {"work": handler}) as listener_calls,
            Calls.running(sessions.dialer, {"work": handler}) as dialer_calls,
        ):
            await sessions.dialer.wait_for_carrier()

            async def call(calls: Calls, payload: bytes, cancel_after: float | None) -> None:
                if cancel_after is None:
                    assert await calls.call("work", payload) == payload[::-1]
                    answered.add(payload)
                    return
                with anyio.move_on_after(cancel_after):
                    if await calls.call("work", payload) == payload[::-1]:
                        answered.add(payload)

            async def cutter() -> None:
                for _ in range(6):
                    await anyio.sleep(chooser.uniform(0.002, 0.03))
                    await sessions.cut(chooser.choice(["dialer", "listener"]))

            kept: set[bytes] = set()
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(cutter)
                for number in range(300):
                    calls = dialer_calls if chooser.random() < 0.5 else listener_calls
                    payload = b"call-%d" % (number,)
                    cancel_after = chooser.uniform(0, 0.01) if chooser.random() < 0.2 else None
                    if cancel_after is None:
                        kept.add(payload)
                    tasks.start_soon(call, calls, payload, cancel_after)
                    if number % 20 == 0:
                        await anyio.sleep(chooser.uniform(0, 0.005))
            assert kept <= answered
            assert all(runs[payload] == 1 for payload in kept), {p: runs[p] for p in kept if runs[p] != 1}
            assert max(runs.values()) == 1
            assert sessions.dialer.carriers > 1
            with anyio.move_on_after(10) as stuck:
                await leave_nothing_behind(sessions)
            if stuck.cancelled_caught:
                dump_sessions(sessions)
                pytest.fail("left channels behind")


class Streams:
    """Numbered messages both ways on ordered channels, by key: what each side sent and received so far."""

    def __init__(self) -> None:
        self.sent: dict[tuple[str, str], int] = {}
        self.got: dict[tuple[str, str], list[bytes]] = {}

    async def run(self, side: str, channel: Channel) -> None:
        """Send the rest of this side's messages, then `End`, while reading the peer's: resumable after a handover."""
        where = (side, channel.key)
        self.got.setdefault(where, [])
        self.sent.setdefault(where, 0)

        async def send() -> None:
            while self.sent[where] < COUNT:
                await channel.send(b"%d" % (self.sent[where],))
                self.sent[where] += 1
            await channel.aclose()

        async def receive() -> None:
            while True:
                try:
                    message = await channel.receive()
                except anyio.EndOfStream:
                    return
                self.got[where].append(message)

        with contextlib.suppress(SessionLost):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(send)
                tasks.start_soon(receive)


@pytest.mark.parametrize("seed", range(8))
async def test_ordered_channels_from_both_sides_survive_handovers_and_cuts(seed: int) -> None:
    """The listener's application follows each handover: it takes the channels it held by key, the rest through `accept`."""
    chooser = random.Random(seed)
    streams = Streams()
    opened_near = 0
    with anyio.fail_after(30):
        async with a_succession() as (succession, dialer), anyio.create_task_group() as outer:

            async def dialer_side() -> None:
                nonlocal opened_near
                async with anyio.create_task_group() as tasks:

                    async def accept_all() -> None:
                        with contextlib.suppress(SessionLost, anyio.EndOfStream):
                            while True:
                                tasks.start_soon(streams.run, "dialer", ordered(await dialer.accept()))

                    tasks.start_soon(accept_all)
                    for _ in range(4):
                        await anyio.sleep(chooser.uniform(0, 0.02))
                        opened_near += 1
                        tasks.start_soon(streams.run, "dialer", await dialer.open("up"))
                    await done.wait()
                    tasks.cancel_scope.cancel()

            held: set[str] = set()
            """Keys of the channels the listener's application holds: it accepted or opened them."""
            opened_far = 0

            async def listener_generation(server: SessionServer, *, task_status: anyio.abc.TaskStatus) -> None:
                nonlocal opened_far
                session = server.sessions.get(dialer.ident)
                if session is None or not session.accepted:
                    session = await server.accept()
                with contextlib.suppress(SessionLost, anyio.EndOfStream):
                    async with anyio.create_task_group() as tasks:
                        task_status.started()
                        for key in held:
                            if key in session.channels:
                                tasks.start_soon(streams.run, "listener", ordered(session.channels[key]))

                        async def accept_all() -> None:
                            with contextlib.suppress(SessionLost, anyio.EndOfStream):
                                while True:
                                    channel = ordered(await session.accept())
                                    held.add(channel.key)
                                    tasks.start_soon(streams.run, "listener", channel)

                        tasks.start_soon(accept_all)
                        while opened_far < 4:
                            await anyio.sleep(chooser.uniform(0, 0.03))
                            channel = await session.open("down")
                            held.add(channel.key)
                            opened_far += 1
                            tasks.start_soon(streams.run, "listener", channel)
                        await anyio.sleep_forever()

            done = anyio.Event()
            outer.start_soon(dialer_side)
            generation = anyio.CancelScope()

            async def follow(server: SessionServer, *, task_status: anyio.abc.TaskStatus) -> None:
                with generation:
                    await listener_generation(server, task_status=task_status)

            await outer.start(follow, succession.server)
            handovers = 0
            for turn in range(10):
                await anyio.sleep(chooser.uniform(0.002, 0.02))
                if chooser.random() < 0.5 and turn < 9:
                    succession.links[-1].cut()
                else:
                    handovers += 1
                    server = await succession.hand_over()
                    generation.cancel()
                    generation = anyio.CancelScope()
                    await outer.start(follow, server)
            while len(streams.got) < 16 or not all(len(got) == COUNT for got in streams.got.values()):
                await anyio.sleep(0.01)
            done.set()
            generation.cancel()
        assert handovers > 0
        mine = {key for side, key in streams.got if side == "dialer"}
        assert mine == {key for side, key in streams.got if side == "listener"}
        for where, got in streams.got.items():
            assert got == expected(COUNT), where
