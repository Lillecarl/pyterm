"""What a session promises: each message once and in order per channel, across lost carriers."""

from __future__ import annotations

import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
import anyio.abc
import pytest
from conftest import a_pair

from pywire.carrier import Carrier
from pywire.inproc import Faults, pipe
from pywire.mux import Mux, Side
from pywire.session import Channel, Session, SessionLost, SessionServer, Settings


@dataclass
class Network:
    """Every link a dialer made, newest last, so a test can cut the live one."""

    links: list[Faults] = field(default_factory=list)
    linked: anyio.Event = field(default_factory=anyio.Event)

    def cut(self) -> None:
        self.links[-1].cut()


@asynccontextmanager
async def a_session_pair(
    settings: Settings | None = None, server: SessionServer | None = None
) -> AsyncIterator[tuple[Session, Session, Network, SessionServer]]:
    network = Network()
    server = server or SessionServer(settings)
    async with anyio.create_task_group() as tasks:

        async def far_side(link: anyio.abc.ByteStream) -> None:
            async with Mux.over(link, Side.LISTENER) as mux:
                await server.serve(mux)

        @asynccontextmanager
        async def redial() -> AsyncIterator[Mux]:
            near, far, faults = pipe()
            network.links.append(faults)
            tasks.start_soon(far_side, far)
            async with Mux.over(near, Side.DIALER) as mux:
                yield mux

        async with Session.dialing(redial, settings) as dialer:
            listener = await server.accept()
            yield dialer, listener, network, server
        tasks.cancel_scope.cancel()


@asynccontextmanager
async def a_session_over(carrier: str, settings: Settings | None = None) -> AsyncIterator[tuple[Session, Session]]:
    """A session over one carrier from the contract's list; a lost carrier is not dialed again."""
    server = SessionServer(settings)
    async with a_pair(carrier) as pair, anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve, pair.listener)
        dialed = False

        @asynccontextmanager
        async def once() -> AsyncIterator[Carrier]:
            nonlocal dialed
            if dialed:
                raise ConnectionError("this carrier cannot be dialed again")
            dialed = True
            yield pair.dialer

        async with Session.dialing(once, settings) as dialer:
            listener = await server.accept()
            yield dialer, listener
        tasks.cancel_scope.cancel()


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
        async with a_session_over(carrier) as (dialer, listener):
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


@pytest.mark.parametrize("seed", range(5))
async def test_every_message_arrives_once_and_in_order_across_cuts(seed: int) -> None:
    """Channels opened by both sides carry numbered messages while the link is cut at random moments."""
    chooser = random.Random(seed)
    count, channels, cuts = 300, 3, 6
    with anyio.fail_after(20):
        async with a_session_pair() as (dialer, listener, network, _):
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
                        network.cut()

                tasks.start_soon(cutter)
            assert len(results) == channels
            for label, got in results.items():
                assert got == expected(count), label
            assert dialer.carriers > 1
            await dialer.wait_idle()
            await listener.wait_idle()


async def test_an_unread_channel_holds_at_most_its_outbox(carrier: str) -> None:
    settings = Settings(outbox=4096)
    with anyio.fail_after(10):
        async with a_session_over(carrier, settings) as (dialer, listener):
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
        async with a_session_over(carrier, settings) as (dialer, listener):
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
        async with a_session_pair(settings) as (dialer, listener, network, _):
            near = await dialer.open("c")
            await near.send(b"before")
            far = await listener.accept()
            assert await far.receive() == b"before"
            await anyio.sleep(0.5)
            network.cut()
            await near.send(b"after")
            assert await far.receive() == b"after"


async def test_cancelled_receives_lose_nothing(carrier: str) -> None:
    """Receives cut short at random, while messages larger than a mux window cross."""
    chooser = random.Random(1)
    messages = [bytes([number]) * chooser.randrange(1, 400_000) for number in range(30)]
    with anyio.fail_after(20):
        async with a_session_over(carrier) as (dialer, listener):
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
        async with a_session_over(carrier, settings) as (dialer, listener):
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
        async with a_session_pair() as (dialer, _, network, server):
            channel = await dialer.open("c")
            await channel.send(b"x")
            await dialer.wait_for_carrier()
            server.sessions.clear()
            network.cut()
            with pytest.raises(SessionLost, match="forgot"):
                while True:
                    await channel.receive()
