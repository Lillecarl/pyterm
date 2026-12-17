"""What a session promises: each message once and in order per channel, across lost carriers."""

from __future__ import annotations

import contextlib
import itertools
import random
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import get_args

import anyio
import pytest
from conftest import (
    CARRIERS,
    SERVER,
    MessageKind,
    Network,
    Sever,
    a_message_network,
    an_nginx,
    an_opener,
    behind,
    message_dialing,
)

from pywire import edge, tunnel, websocket
from pywire.carrier import Arrivals, Carrier
from pywire.inproc import Faults, pipe
from pywire.mux import Mux, MuxArrivals, Side
from pywire.session import Channel, Redial, Session, SessionLost, SessionServer, Settings, affinity
from pywire.signal import Signal
from pywire.sockets import BackDirectory, Sockets, SocketsServer
from pywire.tunnel import TunnelServer
from pywire.websocket import WebSocketServer


@dataclass(frozen=True, slots=True)
class Sessions:
    dialer: Session
    listener: Session
    server: SessionServer
    severs: dict[str, list[Sever]]
    """By side, every carrier's way to sever that side, newest last."""

    async def cut(self, side: str = "dialer") -> None:
        await self.severs[side][-1]()


@asynccontextmanager
async def a_session_over(carrier: str | Network, settings: Settings | None = None) -> AsyncIterator[Sessions]:
    """A session over one kind of carrier, by name in `CARRIERS` or as a network, which the dialer dials anew after each loss."""
    network = CARRIERS[carrier] if isinstance(carrier, str) else carrier
    severs: dict[str, list[Sever]] = {"dialer": [], "listener": []}

    async def serve(listener: Carrier, sever: Sever) -> None:
        severs["listener"].append(sever)
        await server.serve(listener)

    async with SessionServer.running(settings) as server, network(serve) as dial:

        @asynccontextmanager
        async def redial(_session: str) -> AsyncIterator[Carrier]:
            async with dial() as dialed:
                severs["dialer"].append(dialed.sever)
                yield dialed.carrier

        async with Session.dialing(redial, settings) as dialer:
            yield Sessions(dialer, await server.accept(), server, severs)


async def numbered(channel: Channel, count: int) -> None:
    for number in range(count):
        await channel.send(b"%d" % (number,))
    await channel.aclose()


async def read_all(channel: Channel) -> list[bytes]:
    got = []
    while True:
        try:
            got.append(await channel.receive())
        except anyio.EndOfStream:
            return got


def expected(count: int) -> list[bytes]:
    return [b"%d" % (number,) for number in range(count)]


async def test_a_channel_carries_messages_both_ways_and_ends(carrier: str) -> None:
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            near = await dialer.open("jobs")
            await near.send(b"hello")
            far = await listener.accept()
            assert far.label == "jobs"
            assert await far.receive() == b"hello"
            await far.send(b"back")
            assert await near.receive() == b"back"
            await near.aclose()
            await far.aclose()
            with pytest.raises(anyio.EndOfStream):
                await far.receive()
            with pytest.raises(anyio.EndOfStream):
                await near.receive()


@pytest.mark.parametrize("side", ["dialer", "listener"])
async def test_more_channels_at_once_than_a_carrier_queues_still_attach(carrier: str, side: str) -> None:
    """A carrier refuses lanes past its `pending_opens`: the opener waits for the peer to take some first."""
    # Over 64, every carrier's `pending_opens`, and under 128, aioquic's stream limit: an
    # unread channel holds its stream.
    count = 100
    with anyio.fail_after(10):
        async with a_session_over(carrier) as sessions:
            await sessions.dialer.wait_for_carrier()
            opener, other = (
                (sessions.dialer, sessions.listener) if side == "dialer" else (sessions.listener, sessions.dialer)
            )

            async def one(number: int) -> None:
                channel = await opener.open("c%d" % (number,))
                await channel.send(b"x")
                await channel.aclose()

            async with anyio.create_task_group() as tasks:
                for number in range(count):
                    tasks.start_soon(one, number)
            for _ in range(count):
                theirs = await other.accept()
                assert await read_all(theirs) == [b"x"]
                await theirs.aclose()
            assert sessions.dialer.carriers == 1


async def test_a_session_says_when_its_carrier_ends() -> None:
    with anyio.fail_after(10):
        async with a_session_over("mux-inproc") as sessions:
            dialer = sessions.dialer
            await dialer.wait_for_carrier()
            with anyio.move_on_after(0.2) as still_up:
                await dialer.wait_for_carrier_end(1)
            assert still_up.cancelled_caught, "the first carrier ended while it ran"
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(dialer.wait_for_carrier_end, 1)
                await sessions.cut()
            await dialer.wait_for_carrier(2)
            # The first ended long ago: at once.
            await dialer.wait_for_carrier_end(1)


async def test_a_resume_with_more_channels_than_a_carrier_queues_attaches_them_all() -> None:
    """An `attaching` just under the carrier's 64 still holds when the peer resends every ack at the resume."""
    count = 150
    with anyio.fail_after(10):
        async with a_session_over("mux-inproc", Settings(attaching=60)) as sessions:
            await sessions.dialer.wait_for_carrier()
            mine = [await sessions.dialer.open("c%d" % (number,)) for number in range(count)]
            theirs = [await sessions.listener.accept() for _ in range(count)]
            await sessions.cut()
            await sessions.dialer.wait_for_carrier(2)
            for channel in mine:
                await channel.send(b"after")
                await channel.aclose()
            for channel in theirs:
                assert await read_all(channel) == [b"after"]
            assert sessions.dialer.carriers == 2


@pytest.mark.parametrize("seed", range(5))
async def test_every_message_arrives_once_and_in_order_across_cuts(seed: int) -> None:
    """Channels opened by both sides carry numbered messages while the link is cut at random moments."""
    chooser = random.Random(seed)
    count, channels, cuts = 300, 3, 6
    with anyio.fail_after(20):
        async with a_session_over("mux-inproc") as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            results: dict[str, list[bytes]] = {}

            async def reader(channel: Channel) -> None:
                results[channel.label] = await read_all(channel)

            async with anyio.create_task_group() as tasks:
                for index in range(channels):
                    opener, other = (dialer, listener) if index % 2 == 0 else (listener, dialer)
                    if opener is listener:
                        await dialer.wait_for_carrier()
                    mine = await opener.open("c%d" % (index,))
                    tasks.start_soon(numbered, mine, count)
                    tasks.start_soon(reader, mine)
                    theirs = await other.accept()
                    tasks.start_soon(numbered, theirs, count)
                    tasks.start_soon(reader, theirs)

                async def cutter() -> None:
                    for _ in range(cuts):
                        await anyio.sleep(chooser.uniform(0.001, 0.02))
                        await sessions.cut()

                tasks.start_soon(cutter)
            assert len(results) == channels
            for label, got in results.items():
                assert got == expected(count), label
            assert dialer.carriers > 1
            await dialer.wait_idle()
            await listener.wait_idle()


@pytest.mark.parametrize("side", ["dialer", "listener"])
async def test_a_session_resumes_over_a_fresh_carrier_of_every_kind(carrier: str, side: str) -> None:
    """Each cut comes mid-stream, with messages in flight both ways, and a carrier dialed anew carries the rest."""
    per, cuts, padding = 200, 3, b"." * 2000
    phases = [anyio.Event() for _ in range(cuts + 1)]
    delivered, progress = 0, Signal()
    results: dict[str, list[bytes]] = {}

    async def send(channel: Channel) -> None:
        number = 0
        for phase in phases:
            await phase.wait()
            for _ in range(per):
                await channel.send(b"%d" % (number,) + padding)
                number += 1
        await channel.aclose()

    async def read(name: str, channel: Channel) -> None:
        nonlocal delivered
        got = results[name] = []
        while True:
            try:
                got.append(await channel.receive())
            except anyio.EndOfStream:
                return
            delivered += 1
            progress.fire()

    async def until_delivered(count: int) -> None:
        while delivered < count:
            await progress.wait()

    with anyio.fail_after(30):
        async with a_session_over(carrier) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            async with anyio.create_task_group() as tasks:
                near_a = await dialer.open("a")
                await dialer.wait_for_carrier()
                near_b = await listener.open("b")
                far_a, far_b = await listener.accept(), await dialer.accept()
                for name, channel in (
                    ("a dialer", near_a),
                    ("a listener", far_a),
                    ("b listener", near_b),
                    ("b dialer", far_b),
                ):
                    tasks.start_soon(send, channel)
                    tasks.start_soon(read, name, channel)
                for cut in range(cuts):
                    phases[cut].set()
                    await dialer.wait_for_carrier(cut + 1)
                    await until_delivered(4 * per * cut + 2 * per)
                    await sessions.cut(side)
                    assert delivered < 4 * per * (cut + 1), "the cut came after its phase was delivered"
                phases[cuts].set()
            for name, got in results.items():
                assert got == [b"%d" % (number,) + padding for number in range(per * (cuts + 1))], name
            assert dialer.carriers == cuts + 1


async def test_an_unread_channel_holds_at_most_its_outbox(carrier: str) -> None:
    settings = Settings(outbox=4096)
    with anyio.fail_after(10):
        async with a_session_over(carrier, settings) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            near = await dialer.open("flood")
            sent = 0
            with anyio.move_on_after(0.3):
                while True:
                    await near.send(b"x" * 100)
                    sent += 1
            assert near.outbox.size <= settings.outbox
            assert sent < 100
            await listener.accept()


async def test_a_stalled_channel_leaves_its_neighbours_and_their_acks_alone(carrier: str) -> None:
    settings = Settings(outbox=4096)
    with anyio.fail_after(10):
        async with a_session_over(carrier, settings) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            stuck = await dialer.open("stuck")
            with anyio.move_on_after(0.1):
                while True:
                    await stuck.send(b"x" * 100)
            await listener.accept()
            moving = await dialer.open("moving")
            far = await listener.accept()
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(numbered, moving, 500)
                assert await read_all(far) == expected(500)


async def test_a_long_healthy_carrier_does_not_count_against_the_linger() -> None:
    settings = Settings(linger=0.2)
    with anyio.fail_after(5):
        async with a_session_over("mux-inproc", settings) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            near = await dialer.open("c")
            await near.send(b"before")
            far = await listener.accept()
            assert await far.receive() == b"before"
            await anyio.sleep(0.5)
            await sessions.cut()
            await near.send(b"after")
            assert await far.receive() == b"after"


@asynccontextmanager
async def a_session_over_faults(
    settings: Settings, listener_settings: Settings | None = None
) -> AsyncIterator[tuple[Sessions, list[Faults]]]:
    """A session over inproc links, each with its faults, newest last."""
    links: list[Faults] = []
    async with SessionServer.running(listener_settings or settings) as server, anyio.create_task_group() as tasks:
        async with Session.dialing(inproc_redial(server, tasks, links), settings) as dialer:
            yield Sessions(dialer, await server.accept(), server, {}), links
        tasks.cancel_scope.cancel()


def inproc_redial(server: SessionServer, tasks: anyio.abc.TaskGroup, links: list[Faults]) -> Redial:
    """Each dial is a fresh inproc link to *server*; its faults go on *links*."""

    async def serve(far: anyio.abc.ByteStream) -> None:
        async with Mux.over(far, Side.LISTENER) as mux:
            await server.serve(mux)

    @asynccontextmanager
    async def redial(_session: str) -> AsyncIterator[Carrier]:
        near, far, faults = pipe()
        links.append(faults)
        tasks.start_soon(serve, far)
        async with Mux.over(near, Side.DIALER) as mux:
            yield mux

    return redial


async def test_channels_done_on_a_steady_carrier_leave_nothing_behind() -> None:
    """Without a new Hello to prune it, the record of finished channels still empties."""
    with anyio.fail_after(5):
        async with a_session_over_faults(Settings()) as (sessions, _):
            for opener, other in [(sessions.dialer, sessions.listener)] * 20 + [
                (sessions.listener, sessions.dialer)
            ] * 20:
                mine = await opener.open("c")
                await mine.send(b"x")
                theirs = await other.accept()
                assert await theirs.receive() == b"x"
                await mine.aclose()
                await theirs.aclose()
                assert await read_all(mine) == []
                assert await read_all(theirs) == []
            for session in (sessions.dialer, sessions.listener):
                await session.wait_idle()
                while session._finished:
                    await session._changed.wait()
            assert sessions.dialer.carriers == 1


async def test_a_session_whose_dialer_vanishes_expires() -> None:
    """The dialer's `Bye` never arrives: the listener notices the silence, then waits out the linger."""
    settings = Settings(linger=0.3, heartbeat=0.05, heartbeat_timeout=0.2)
    links: list[Faults] = []
    with anyio.fail_after(5):
        async with SessionServer.running(settings) as server, anyio.create_task_group() as tasks:
            async with Session.dialing(inproc_redial(server, tasks, links), settings) as dialer:
                near = await dialer.open("c")
                await near.send(b"x")
                far = await (await server.accept()).accept()
                assert await far.receive() == b"x"
                links[-1].stall()
            with pytest.raises(SessionLost, match="stayed away"):
                await far.receive()
            assert not server.sessions
            tasks.cancel_scope.cancel()


async def test_delivered_waits_until_the_peer_has_read_everything() -> None:
    with anyio.fail_after(5):
        async with a_session_over_faults(Settings()) as (sessions, links):
            near = await sessions.dialer.open("c")
            await near.send(b"first")
            far = await sessions.listener.accept()
            assert await far.receive() == b"first"
            await near.delivered()
            await near.send(b"unread")
            near.close()
            with anyio.move_on_after(0.2) as waited:
                await near.delivered()
            assert waited.cancelled_caught
            links[-1].stall()
            read: list[bytes] = []
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(lambda: _collect(far, read))
                with anyio.move_on_after(0.2) as waited:
                    await near.delivered()
                assert waited.cancelled_caught
                links[-1].resume()
                await near.delivered()
            assert read == [b"unread"]


async def test_an_ack_waits_its_delay_unless_a_quarter_of_the_outbox_was_read() -> None:
    settings = Settings(ack_delay=30.0, outbox=4096)
    with anyio.fail_after(5):
        async with a_session_over_faults(settings) as (sessions, _links):
            near = await sessions.dialer.open("c")
            far = await sessions.listener.accept()
            await near.send(b"small")
            assert await far.receive() == b"small"
            with anyio.move_on_after(0.2) as waited:
                await near.delivered()
            assert waited.cancelled_caught
            await near.send(b"x" * 1024)
            assert await far.receive() == b"x" * 1024
            await near.delivered()


async def _collect(channel: Channel, into: list[bytes]) -> None:
    into.extend(await read_all(channel))


async def test_a_dialer_that_starts_over_ends_the_session_it_replaces() -> None:
    """The old session's dialer gave up: the listener ends it at once, though its linger is 30 s."""
    links: list[Faults] = []
    with anyio.fail_after(3):
        async with SessionServer.running(Settings(linger=30.0)) as server, anyio.create_task_group() as tasks:
            first = inproc_redial(server, tasks, links)

            @asynccontextmanager
            async def once(session: str) -> AsyncIterator[Carrier]:
                if links:
                    raise SessionLost("the link is gone")
                async with first(session) as carrier:
                    yield carrier

            async with Session.dialing(once) as old:
                await (await old.open("c")).send(b"x")
                served = await server.accept()
                far = await served.accept()
                assert await far.receive() == b"x"
                links[-1].cut()
                with pytest.raises(SessionLost):
                    await old.wait_for_carrier(2)
            async with Session.dialing(inproc_redial(server, tasks, links), replaces=old.ident) as new:
                await (await new.open("c")).send(b"y")
                with pytest.raises(SessionLost, match="started over"):
                    await far.receive()
                assert old.ident not in server.sessions
            tasks.cancel_scope.cancel()


async def test_an_error_in_the_dialing_block_comes_out_bare() -> None:
    with anyio.fail_after(2):
        async with SessionServer.running() as server, anyio.create_task_group() as tasks:
            with pytest.raises(LookupError, match="the block's own"):
                async with Session.dialing(inproc_redial(server, tasks, [])):
                    raise LookupError("the block's own")
            tasks.cancel_scope.cancel()


async def test_a_redial_that_raises_session_lost_ends_the_session_at_once() -> None:
    links: list[Faults] = []
    with anyio.fail_after(2):
        async with SessionServer.running() as server, anyio.create_task_group() as tasks:
            first = inproc_redial(server, tasks, links)

            @asynccontextmanager
            async def once(session: str) -> AsyncIterator[Carrier]:
                if links:
                    raise SessionLost("nobody listens there now")
                async with first(session) as carrier:
                    yield carrier

            async with Session.dialing(once) as dialer:
                near = await dialer.open("c")
                await near.send(b"x")
                links[-1].cut()
                with pytest.raises(SessionLost, match="nobody listens"):
                    await near.receive()
            tasks.cancel_scope.cancel()


async def test_the_listener_waits_out_the_dialers_shorter_linger() -> None:
    """A dialer that names a linger of 0.2 s is forgotten after it, though the listener's own is 30 s."""
    links: list[Faults] = []
    with anyio.fail_after(3):
        async with SessionServer.running(Settings(linger=30.0)) as server, anyio.create_task_group() as tasks:
            first = inproc_redial(server, tasks, links)

            @asynccontextmanager
            async def once(session: str) -> AsyncIterator[Carrier]:
                if links:
                    raise OSError("the dialer is gone")
                async with first(session) as carrier:
                    yield carrier

            async with Session.dialing(once, Settings(linger=0.2)) as dialer:
                near = await dialer.open("c")
                await near.send(b"x")
                served = await server.accept()
                far = await served.accept()
                assert await far.receive() == b"x"
                assert served.linger == 0.2
                links[-1].cut()
                with pytest.raises(SessionLost, match=r"stayed away for 0\.2 "):
                    await far.receive()
            tasks.cancel_scope.cancel()


async def test_a_dialer_that_closes_ends_the_session_at_once() -> None:
    with anyio.fail_after(2):
        async with SessionServer.running() as server, anyio.create_task_group() as tasks:
            async with Session.dialing(inproc_redial(server, tasks, [])) as dialer:
                near = await dialer.open("c")
                await near.send(b"x")
                far = await (await server.accept()).accept()
                assert await far.receive() == b"x"
            with pytest.raises(SessionLost, match="closed"):
                await far.receive()
            await anyio.wait_all_tasks_blocked()
            assert not server.sessions
            tasks.cancel_scope.cancel()


async def test_a_session_whose_dialer_returns_in_time_lives_on() -> None:
    """Cuts closer together than the linger, and longer in total, do not expire it."""
    settings = Settings(linger=1.0)
    with anyio.fail_after(5):
        async with a_session_over_faults(settings) as (sessions, links):
            near = await sessions.dialer.open("c")
            await near.send(b"0")
            far = await sessions.listener.accept()
            for number in range(1, 5):
                assert await far.receive() == b"%d" % (number - 1,)
                links[-1].cut()
                await anyio.sleep(0.4)
                await near.send(b"%d" % (number,))
            assert await far.receive() == b"4"
            assert sessions.listener.failure is None
            assert sessions.server.sessions == {sessions.listener.ident: sessions.listener}


async def test_a_stalled_carrier_that_resumes_delivers_what_waited() -> None:
    """More than the link and the lane's window hold waits while it stalls, and all of it arrives after."""
    message, count = b"x" * 100_000, 5
    with anyio.fail_after(5):
        async with a_session_over_faults(Settings()) as (sessions, links):
            near = await sessions.dialer.open("c")
            far = await sessions.listener.accept()
            links[-1].stall()
            for _ in range(count):
                await near.send(message)
            await anyio.sleep(0.05)
            assert near.unwritten > 0
            links[-1].resume()
            for _ in range(count):
                assert await far.receive() == message
            await near.writable()
            assert near.unwritten == 0
            assert len(links) == 1


async def test_a_carrier_gone_silent_is_replaced() -> None:
    """A link that stops passing bytes raises nothing; the heartbeat ends it and the dialer brings another."""
    settings = Settings(heartbeat=0.05, heartbeat_timeout=0.3)
    with anyio.fail_after(5):
        async with a_session_over_faults(settings) as (sessions, links):
            near = await sessions.dialer.open("c")
            await near.send(b"before")
            far = await sessions.listener.accept()
            assert await far.receive() == b"before"
            links[-1].stall()
            await near.send(b"after")
            assert await far.receive() == b"after"
            assert len(links) == 2
            assert sessions.dialer.carriers == sessions.listener.carriers == 2
            assert isinstance(sessions.dialer.last_failure, TimeoutError)


@pytest.mark.parametrize(
    "listener_heartbeat",
    [pytest.param(None, id="same"), pytest.param(Settings(heartbeat=0.7, heartbeat_timeout=2.0), id="slower")],
)
async def test_an_idle_healthy_carrier_outlives_many_heartbeats(listener_heartbeat: Settings | None) -> None:
    """Also when the listener pings at a pace slower than the dialer's own timeout."""
    settings = Settings(heartbeat=0.02, heartbeat_timeout=0.5)
    with anyio.fail_after(5):
        async with a_session_over_faults(settings, listener_heartbeat) as (sessions, links):
            near = await sessions.dialer.open("c")
            await near.send(b"before")
            far = await sessions.listener.accept()
            assert await far.receive() == b"before"
            await anyio.sleep(1)
            await near.send(b"after")
            assert await far.receive() == b"after"
            assert len(links) == 1
            assert sessions.dialer.carriers == sessions.listener.carriers == 1


@pytest.mark.parametrize("kind", get_args(MessageKind))
@pytest.mark.parametrize(
    ("heartbeat", "steady"), [pytest.param(0.2, True, id="beats"), pytest.param(3.0, False, id="quiet")]
)
async def test_the_heartbeat_keeps_a_carrier_through_nginx_open(
    kind: MessageKind, heartbeat: float, steady: bool
) -> None:
    """nginx resets a call or a WebSocket quiet for its timeouts, 1 s here.

    A heartbeat under that keeps the carrier; one over it redials.
    """
    settings = Settings(heartbeat=heartbeat, heartbeat_timeout=heartbeat * 4)
    with anyio.fail_after(10):
        async with a_session_over(a_message_network(kind, proxied=True, timeout="1s"), settings) as sessions:
            near = await sessions.dialer.open("c")
            await near.send(b"before")
            far = await sessions.listener.accept()
            assert await far.receive() == b"before"
            await anyio.sleep(2.5)
            await near.send(b"after")
            assert await far.receive() == b"after"
            assert (sessions.dialer.carriers == 1) is steady


def test_a_heartbeat_timeout_must_exceed_the_heartbeat() -> None:
    with pytest.raises(ValueError, match="heartbeat"):
        Settings(heartbeat=1, heartbeat_timeout=1)


async def test_cancelled_receives_lose_nothing(carrier: str) -> None:
    """Receives cut short at random, while messages larger than a mux window cross."""
    chooser = random.Random(1)
    messages = [bytes([number]) * chooser.randrange(1, 400_000) for number in range(30)]
    with anyio.fail_after(20):
        async with a_session_over(carrier) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            near = await dialer.open("c")
            far = await listener.accept()
            got: list[bytes] = []
            cancelled = 0
            async with anyio.create_task_group() as tasks:

                async def send() -> None:
                    for message in messages:
                        await near.send(message)
                    await near.aclose()

                tasks.start_soon(send)
                while True:
                    with anyio.move_on_after(chooser.uniform(0, 0.002)) as scope:
                        try:
                            got.append(await far.receive())
                        except anyio.EndOfStream:
                            break
                    cancelled += scope.cancelled_caught
            assert got == messages
            assert cancelled > 0


async def test_a_cancelled_send_sends_all_of_its_message_or_none(carrier: str) -> None:
    """Sends cut short while the peer reads nothing and the outbox holds more than a mux window."""
    settings = Settings(outbox=1 << 20)
    with anyio.fail_after(10):
        async with a_session_over(carrier, settings) as sessions:
            dialer, listener = sessions.dialer, sessions.listener
            near = await dialer.open("c")
            sent: list[bytes] = []
            for number in range(40):
                message = bytes([number]) * 65536
                with anyio.move_on_after(0.01) as scope:
                    await near.send(message)
                if not scope.cancelled_caught:
                    sent.append(message)
            assert 0 < len(sent) < 40
            far = await listener.accept()
            got = [await far.receive() for _ in sent]
            assert got == sent


async def test_a_listener_that_forgot_the_session_ends_it() -> None:
    with anyio.fail_after(5):
        async with a_session_over("mux-inproc") as sessions:
            channel = await sessions.dialer.open("c")
            await channel.send(b"x")
            await sessions.dialer.wait_for_carrier()
            sessions.server.sessions.clear()
            await sessions.cut()
            with pytest.raises(SessionLost, match="forgot"):
                while True:
                    await channel.receive()


@pytest.mark.parametrize("kind", ["sockets", "mux", "tunnel", "websocket"])
async def test_serve_all_serves_each_carrier_that_arrives(kind: str) -> None:
    """A server that takes carriers from a listener carries a session across a lost one, and ends with the listener."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        path, backs, names = f"{where}/listener", f"{where}/backs", itertools.count()
        await anyio.Path(backs).mkdir()
        severs: list[Sever] = []

        @asynccontextmanager
        async def arrivals() -> AsyncIterator[Arrivals]:
            listener = await anyio.create_unix_listener(path)
            if kind == "sockets":
                async with SocketsServer.serving(listener, BackDirectory(backs)) as sockets:
                    yield sockets
            elif kind == "tunnel":
                async with TunnelServer.serving(listener) as tunnels:
                    yield tunnels
            elif kind == "websocket":
                async with WebSocketServer.serving(listener) as sockets:
                    yield sockets
            else:
                async with listener:
                    yield MuxArrivals(listener)

        @asynccontextmanager
        async def redial(session: str) -> AsyncIterator[Carrier]:
            if kind == "sockets":
                back = f"back-{next(names)}"
                async with Sockets.dialing(
                    await anyio.create_unix_listener(f"{backs}/{back}"), anyio.UNIXConnectable(path), back
                ) as carrier:
                    severs.append(carrier.close)
                    yield carrier
            elif kind == "tunnel":
                link = await anyio.connect_unix(path)
                async with tunnel.dialing(link, headers=affinity(session)) as mux:
                    severs.append(link.aclose)
                    yield mux
            elif kind == "websocket":
                link = await anyio.connect_unix(path)
                async with websocket.dialing(link, "localhost", headers=affinity(session)) as mux:
                    severs.append(link.aclose)
                    yield mux
            else:
                async with Mux.over(await anyio.connect_unix(path), Side.DIALER) as mux:
                    severs.append(mux._link.aclose)
                    yield mux

        async with SessionServer.running() as server, anyio.create_task_group() as tasks:
            async with arrivals() as listener:
                tasks.start_soon(server.serve_all, listener)
                async with Session.dialing(redial) as dialer:
                    near = await dialer.open("c")
                    await near.send(b"before")
                    far = await (await server.accept()).accept()
                    assert await far.receive() == b"before"
                    await severs[-1]()
                    await near.send(b"after")
                    assert await far.receive() == b"after"
                    assert dialer.carriers == 2


async def _echo(session: Session) -> None:
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        channel = await session.accept()
        while True:
            await channel.send(await channel.receive())


async def _an_echo_backend(kind: MessageKind, listener: anyio.abc.SocketListener, held: set[str]) -> None:
    """Echo every channel of every session that reaches *listener*, and note each session in *held*."""
    async with (
        SessionServer.running() as sessions,
        SERVER[kind].serving(listener) as arrivals,
        anyio.create_task_group() as tasks,
    ):
        tasks.start_soon(sessions.serve_all, arrivals)
        while True:
            session = await sessions.accept()
            held.add(session.ident)
            tasks.start_soon(_echo, session)


@pytest.mark.parametrize("kind", get_args(MessageKind))
async def test_a_balancer_that_hashes_the_session_header_resumes_each_session_on_its_backend(
    kind: MessageKind,
) -> None:
    """nginx hashes `pywire-session` over two backends: a redial reaches the backend that holds the session.

    New sessions come until each backend holds one. Without the header, nginx
    picks round robin, and a redial reaches the backend that forgot the session.
    """
    with anyio.fail_after(20), tempfile.TemporaryDirectory() as where:
        held: list[set[str]] = [set(), set()]
        links: list[anyio.abc.ByteStream] = []

        @asynccontextmanager
        async def redial(session: str) -> AsyncIterator[Carrier]:
            link = await anyio.connect_unix(front)
            links.append(link)
            async with message_dialing(kind, link, affinity(session)) as mux:
                yield mux

        listeners = [await anyio.create_unix_listener(behind(where, kind, n)) for n in range(2)]
        async with an_nginx(where, backends=2) as front, anyio.create_task_group() as tasks:
            for listener, sessions in zip(listeners, held, strict=True):
                tasks.start_soon(_an_echo_backend, kind, listener, sessions)
            await _resume_until_each_backend_holds_one(redial, links, held)
            tasks.cancel_scope.cancel()


async def _resume_until_each_backend_holds_one(
    redial: Redial, links: list[anyio.abc.ByteStream], held: list[set[str]]
) -> None:
    """Dial sessions until each backend holds one; sever each session's first carrier and echo across the redial."""
    while not all(held):
        async with Session.dialing(redial) as dialer:
            channel = await dialer.open("echo")
            await channel.send(b"before")
            assert await channel.receive() == b"before"
            await links[-1].aclose()
            await channel.send(b"after")
            assert await channel.receive() == b"after"
            assert dialer.carriers == 2
    assert not held[0] & held[1]


@pytest.mark.parametrize("down", get_args(MessageKind))
async def test_an_edge_carries_the_session_header_on_to_the_balancer_past_it(down: MessageKind) -> None:
    """A session dials an edge, which carries it through nginx to one of two backends.

    Without the edge copying `pywire-session` upstream, nginx picks round robin
    and the redial reaches the backend that forgot the session.
    """
    up: MessageKind = "websocket" if down == "tunnel" else "tunnel"
    with anyio.fail_after(20), tempfile.TemporaryDirectory() as where:
        held: list[set[str]] = [set(), set()]
        links: list[anyio.abc.ByteStream] = []
        path = f"{where}/edge"

        @asynccontextmanager
        async def redial(session: str) -> AsyncIterator[Carrier]:
            link = await anyio.connect_unix(path)
            links.append(link)
            async with message_dialing(down, link, affinity(session)) as mux:
                yield mux

        listeners = [await anyio.create_unix_listener(behind(where, up, n)) for n in range(2)]
        async with (
            an_nginx(where, backends=2) as front,
            an_opener(up, front) as opener,
            SERVER[down].serving(await anyio.create_unix_listener(path)) as arrivals,
            anyio.create_task_group() as tasks,
        ):
            for listener, sessions in zip(listeners, held, strict=True):
                tasks.start_soon(_an_echo_backend, up, listener, sessions)
            tasks.start_soon(edge.serve, arrivals, opener)
            await _resume_until_each_backend_holds_one(redial, links, held)
            tasks.cancel_scope.cancel()
