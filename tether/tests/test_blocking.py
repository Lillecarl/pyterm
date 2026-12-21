"""The blocking dialer: what a `SessionServer` sees of it is what it sees of `Session.dialing`, for one channel."""

from __future__ import annotations

import dataclasses
import math
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio
import anyio.abc
import pytest

from tether import blocking, mux, timing
from tether.blocking import BlockingChannel, Lost
from tether.carrier import Carrier
from tether.mux import Mux, Side
from tether.session import BYE_TIMEOUT, Channel, Session, SessionLost, SessionServer, Settings

Client = Callable[[socket.socket, list[bytes]], Awaitable[list[bytes]]]
"""Dial over a connected socket, send each message, and read the answers to the peer's `End`."""


async def _blocking_client(sock: socket.socket, sends: list[bytes]) -> list[bytes]:
    def run() -> list[bytes]:
        answers: list[bytes] = []
        with BlockingChannel.dialing(sock, "c", blocking.Settings(linger=1.0)) as channel:
            for payload in sends:
                channel.send(payload)
            while True:
                try:
                    answers.append(channel.receive())
                except EOFError:
                    return answers

    return await anyio.to_thread.run_sync(run)


async def _async_client(sock: socket.socket, sends: list[bytes]) -> list[bytes]:
    links = [await anyio.abc.UNIXSocketStream.from_socket(sock)]

    @asynccontextmanager
    async def redial(_session: str) -> AsyncIterator[Carrier]:
        if not links:
            raise SessionLost("one carrier only")
        async with Mux.over(links.pop(), Side.DIALER) as carrier:
            yield carrier

    answers: list[bytes] = []
    async with Session.dialing(redial, Settings(linger=1.0)) as session:
        channel = await session.open("c")
        for payload in sends:
            await channel.send(payload)
        with pytest.raises(anyio.EndOfStream):
            while True:
                answers.append(await channel.receive())
    return answers


CLIENTS: dict[str, Client] = {"blocking": _blocking_client, "async": _async_client}


@asynccontextmanager
async def a_server(
    settings: Settings | None = None,
) -> AsyncIterator[tuple[SessionServer, Callable[[], socket.socket]]]:
    """A server, and a way to get a socket connected to it: each serves one carrier."""
    async with SessionServer.running(settings) as server, anyio.create_task_group() as tasks:

        async def serve(far: socket.socket) -> None:
            async with Mux.over(await anyio.abc.UNIXSocketStream.from_socket(far), Side.LISTENER) as carrier:
                await server.serve(carrier)

        def connect() -> socket.socket:
            near, far = socket.socketpair()
            tasks.start_soon(serve, far)
            return near

        yield server, connect
        tasks.cancel_scope.cancel()


async def _answer(server: SessionServer, replies: list[bytes]) -> tuple[Session, Channel, list[bytes]]:
    """Take the next session's channel, read what it carries until *replies* are due, answer, and close."""
    session = await server.accept()
    channel = await session.accept()
    assert isinstance(channel, Channel)
    asked = [await channel.receive()]
    for reply in replies:
        await channel.send(reply)
    await channel.aclose()
    return session, channel, asked


@pytest.mark.parametrize("client", CLIENTS)
async def test_both_dialers_ask_and_hear_alike(client: str) -> None:
    with anyio.fail_after(5):
        async with a_server() as (server, connect), anyio.create_task_group() as tasks:
            heard: list[list[bytes]] = []

            async def ask() -> None:
                heard.append(await CLIENTS[client](connect(), [b"ask"]))

            tasks.start_soon(ask)
            session, channel, asked = await _answer(server, [b"one", b"two"])
            assert (channel.label, asked) == ("c", [b"ask"])
            assert channel.key == blocking.KEY
            # `Bye`: the server lets go of the session at once, not after its linger.
            with pytest.raises(SessionLost, match="the dialer closed the session"):
                await session.wait_idle()
            assert session.peer_linger == 1.0
    assert heard == [[b"one", b"two"]]


@pytest.mark.parametrize("client", CLIENTS)
async def test_both_dialers_carry_more_than_a_window_and_an_outbox(client: str) -> None:
    """A request past the HTTP/2 windows, and an answer past the server's outbox: only acks let it through."""
    big = bytes(range(256)) * 4096
    replies = [big] * 6
    with anyio.fail_after(10):
        async with a_server() as (server, connect), anyio.create_task_group() as tasks:
            heard: list[list[bytes]] = []

            async def ask() -> None:
                heard.append(await CLIENTS[client](connect(), [big]))

            tasks.start_soon(ask)
            _session, _channel, asked = await _answer(server, replies)
    assert asked == [big]
    assert heard == [replies]


@pytest.mark.parametrize("client", CLIENTS)
async def test_both_dialers_keep_a_slow_answer_alive_with_heartbeats(client: str) -> None:
    quick = Settings(heartbeat=0.05, heartbeat_timeout=0.2, linger=0.1)
    with anyio.fail_after(5):
        async with a_server(quick) as (server, connect), anyio.create_task_group() as tasks:
            heard: list[list[bytes]] = []

            async def ask() -> None:
                sock = connect()
                if client == "blocking":
                    settings = blocking.Settings(linger=0.1, heartbeat=0.05, heartbeat_timeout=0.2)

                    def run() -> list[bytes]:
                        with BlockingChannel.dialing(sock, "c", settings) as channel:
                            channel.send(b"ask")
                            return [channel.receive()]

                    heard.append(await anyio.to_thread.run_sync(run))
                else:
                    heard.append(await _async_client_with(sock, quick))

            tasks.start_soon(ask)
            session = await server.accept()
            channel = await session.accept()
            assert isinstance(channel, Channel)
            await channel.receive()
            await anyio.sleep(1.0)
            await channel.send(b"late")
    assert heard == [[b"late"]]
    assert session.carriers == 1


async def _async_client_with(sock: socket.socket, settings: Settings) -> list[bytes]:
    links = [await anyio.abc.UNIXSocketStream.from_socket(sock)]

    @asynccontextmanager
    async def redial(_session: str) -> AsyncIterator[Carrier]:
        if not links:
            raise SessionLost("one carrier only")
        async with Mux.over(links.pop(), Side.DIALER) as carrier:
            yield carrier

    async with Session.dialing(redial, settings) as session:
        channel = await session.open("c")
        await channel.send(b"ask")
        return [await channel.receive()]


def _dial_alone(sock: socket.socket, settings: blocking.Settings | None = None) -> str:
    """Dial *sock* and ask once: why the carrier was lost."""
    with pytest.raises(Lost) as lost, BlockingChannel.dialing(sock, "c", settings) as channel:
        channel.send(b"ask")
        channel.receive()
    return str(lost.value)


def test_a_peer_that_closes_unanswered_is_lost() -> None:
    near, far = socket.socketpair()
    far.close()
    reason = _dial_alone(near)
    assert "the carrier failed" in reason or "closed the carrier" in reason


def test_a_silent_peer_is_lost_after_the_hello_timeout() -> None:
    near, far = socket.socketpair()
    with far:
        began = time.monotonic()
        assert "never answered" in _dial_alone(near, blocking.Settings(hello_timeout=0.2))
        assert time.monotonic() - began < 2


def test_the_timeouts_count_as_tether_timing_says(monkeypatch: pytest.MonkeyPatch) -> None:
    # A suite replaces `timing.Patience` to count fairly; this one never runs out, so the silent peer is waited for
    # past its 0.2 s hello until `within`, counted by the same patience, which this one ends at once.
    class Endless(timing.Patience):
        def left(self, since: timing.Mark, seconds: float) -> float:
            return 0.0 if seconds == 0.5 else math.inf

    monkeypatch.setattr(timing, "Patience", Endless)
    near, far = socket.socketpair()
    with (
        far,
        pytest.raises(TimeoutError),
        BlockingChannel.dialing(near, "c", blocking.Settings(hello_timeout=0.2)) as c,
    ):
        c.receive(0.5)


def test_a_peer_that_speaks_something_else_is_lost() -> None:
    # h2 reads these bytes as the head of a 4.7 MB frame and waits for its body, as the async dialer's does:
    # what ends the dial is the peer's close.
    near, far = socket.socketpair()
    with far:
        far.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        far.shutdown(socket.SHUT_WR)
        reason = _dial_alone(near, blocking.Settings(hello_timeout=5.0))
    assert "closed the carrier" in reason or "the carrier failed" in reason


async def test_a_deadline_ends_a_wait_and_leaves_the_channel() -> None:
    with anyio.fail_after(5):
        async with a_server() as (server, connect):
            sock = connect()

            def run() -> bytes:
                with BlockingChannel.dialing(sock, "c") as channel:
                    channel.send(b"ask")
                    with pytest.raises(TimeoutError):
                        channel.receive(0.1)
                    return channel.receive()

            async with anyio.create_task_group() as tasks:
                heard: list[bytes] = []

                async def ask() -> None:
                    heard.append(await anyio.to_thread.run_sync(run))

                tasks.start_soon(ask)
                session = await server.accept()
                channel = await session.accept()
                assert isinstance(channel, Channel)
                await channel.receive()
                await anyio.sleep(0.3)
                await channel.send(b"after")
    assert heard == [b"after"]


def test_its_settings_are_the_sessions_and_the_muxs() -> None:
    mine = dataclasses.asdict(blocking.Settings())
    session = dataclasses.asdict(Settings())
    assert mine["window"] == mux.Settings().window
    assert mine["bye_timeout"] == BYE_TIMEOUT
    shared = {name: value for name, value in mine.items() if name not in ("window", "bye_timeout")}
    assert shared == {name: session[name] for name in shared}


def test_it_loads_no_event_loop() -> None:
    probe = "import sys, tether.blocking; print(sorted({'anyio', 'asyncio', 'trio'} & set(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
