"""What the HTTP/2 mux adds to the carrier contract: refusals, pings, and a link's faults."""

from __future__ import annotations

import os

import anyio
import anyio.abc
import pytest
from conftest import MuxPair, a_mux_pair
from h2.connection import ConnectionState
from h2.errors import ErrorCodes

from tether import mux
from tether.inproc import pipe
from tether.mux import Mux, Settings, Side


async def test_a_reset_breaks_the_peers_stream(link: str) -> None:
    with anyio.fail_after(5):
        async with a_mux_pair(link) as pair:
            near = await pair.dialer.open("doomed")
            await near.send(b"x")
            far = await pair.listener.accept()
            await near.aclose()
            with pytest.raises(anyio.BrokenResourceError):
                while True:
                    await far.receive()


async def test_a_close_after_both_eofs_delivers_what_was_queued(link: str) -> None:
    """With both ends' EOFs queued or read, a close is a goodbye and not a reset: an edge closes this way."""
    # More than one window, so most of it still waits in the outbox when the close comes.
    words = b"last words" * 60_000
    with anyio.fail_after(5):
        async with a_mux_pair(link, Settings(send_buffer=len(words))) as pair:
            near = await pair.dialer.open("goodbye")
            far = await pair.listener.accept()
            await far.send_eof()
            with pytest.raises(anyio.EndOfStream):
                await near.receive()
            await near.send(words)
            await near.send_eof()
            await near.aclose()
            got = b""
            with pytest.raises(anyio.EndOfStream):
                while True:
                    got += await far.receive()
            assert got == words


async def test_the_connection_window_comes_back_past_its_size(link: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given back in halves: with a connection window of two default ones, a megabyte needs it back many times."""
    monkeypatch.setattr(mux, "MAX_WINDOW", 2 * mux.DEFAULT_WINDOW)
    data = os.urandom(1 << 20)
    with anyio.fail_after(5):
        async with a_mux_pair(link) as pair:
            near = await pair.dialer.open("much")
            far = await pair.listener.accept()
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(near.send, data)
                got = bytearray()
                while len(got) < len(data):
                    got += await far.receive()
            assert got == data


class _HeldGoodbye(anyio.abc.ByteStream):
    """A link that holds the mux's goodbye back until a lane has closed."""

    def __init__(self, link: anyio.abc.ByteStream) -> None:
        self.link = link
        self.mux: Mux | None = None
        self.saying_goodbye = anyio.Event()
        self.lane_closed = anyio.Event()

    async def send(self, item: bytes) -> None:
        if self.mux is not None and self.mux._h2.state_machine.state is ConnectionState.CLOSED:
            self.saying_goodbye.set()
            await self.lane_closed.wait()
        await self.link.send(item)

    async def receive(self, max_bytes: int = 65536) -> bytes:
        return await self.link.receive(max_bytes)

    async def send_eof(self) -> None:
        await self.link.send_eof()

    async def aclose(self) -> None:
        await self.link.aclose()


async def test_a_lane_closed_while_its_mux_says_goodbye_closes_quietly() -> None:
    """A mux's goodbye waits on the link, and another task may close a lane meanwhile, as an edge does."""
    a, b, _ = pipe()
    held = _HeldGoodbye(a)
    with anyio.fail_after(5):
        async with Mux.over(b, Side.LISTENER), anyio.create_task_group() as tasks:
            async with Mux.over(held, Side.DIALER) as dialer:
                held.mux = dialer
                lane = await dialer.open("lane")

                async def close_it() -> None:
                    await held.saying_goodbye.wait()
                    await lane.aclose()
                    held.lane_closed.set()

                tasks.start_soon(close_it)
                # Settle the opening exchange, or the reader may fail the mux on it during the goodbye.
                await dialer.ping()


async def test_a_ping_goes_around_a_stalled_file(link: str) -> None:
    with anyio.fail_after(10):
        async with a_mux_pair(link) as pair, anyio.create_task_group() as tasks:
            file = await pair.dialer.open("file")
            tasks.start_soon(file.send, os.urandom(8 * 1024 * 1024))
            await pair.listener.accept()
            assert await pair.dialer.ping() >= 0
            assert await pair.listener.ping() >= 0
            tasks.cancel_scope.cancel()


async def test_opens_past_the_pending_limit_are_refused(link: str) -> None:
    settings = Settings(pending_opens=2)
    with anyio.fail_after(5):
        async with a_mux_pair(link, settings) as pair:
            streams = [await pair.dialer.open(f"s{i}") for i in range(4)]
            with pytest.raises(anyio.BrokenResourceError):
                await streams[3].receive()
            assert pair.listener.refused == 2
            assert (await pair.listener.accept()).label == "s0"


async def test_the_listener_opens_lanes_on_calls_the_dialer_opened(link: str) -> None:
    """A proxy passes only streams its client opens, so every lane is on an odd id, past the spares too."""
    with anyio.fail_after(5):
        async with a_mux_pair(link, Settings(spares=2)) as pair:
            opened = [await pair.listener.open(f"l{i}") for i in range(5)]
            accepted = [await pair.dialer.accept() for _ in opened]
            assert [lane.label for lane in accepted] == [lane.label for lane in opened]
            assert all(lane.ident % 2 == 1 for lane in opened)
            for far, near in zip(opened, accepted, strict=True):
                await far.send(far.label.encode())
                assert await near.receive() == far.label.encode()
                await near.send(b"back")
                assert await far.receive() == b"back"
                await far.send_eof()
                await near.send_eof()
                with pytest.raises(anyio.EndOfStream):
                    await near.receive()
                with pytest.raises(anyio.EndOfStream):
                    await far.receive()


async def _reset_spares(pair: MuxPair) -> None:
    """Do what a proxy's idle timeout does to the listener's spares, and wait until the dialer has read it."""
    await pair.listener.open("first")
    await pair.listener.ping()
    for ident in pair.listener._spares:
        pair.listener._reset(ident, ErrorCodes.CANCEL)
    pair.listener._spares.clear()
    await pair.listener.ping()


async def test_a_spare_reset_after_a_while_is_replaced(link: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mux, "SPARE_MIN_LIFE", 0.0)
    with anyio.fail_after(5):
        async with a_mux_pair(link, Settings(spares=2)) as pair:
            await _reset_spares(pair)
            opened = [await pair.listener.open(f"l{i}") for i in range(3)]
            assert [(await pair.dialer.accept()).label for _ in range(4)] == ["first", "l0", "l1", "l2"]
            assert opened


async def test_a_spare_reset_at_once_stops_the_spares(link: str) -> None:
    with anyio.fail_after(5):
        async with a_mux_pair(link, Settings(spares=2, spare_timeout=0.3)) as pair:
            await _reset_spares(pair)
            await pair.dialer.ping()
            with pytest.raises(anyio.BrokenResourceError, match="no spare call"):
                await pair.listener.open("never")
            # The open failed, not the mux.
            await pair.dialer.ping()


async def test_spares_refused_before_the_stream_limit_arrived_come_back(link: str) -> None:
    """The dialer parks before it knows the listener's limit; the listener refuses what is over it."""
    with anyio.fail_after(5):
        async with a_mux_pair(link, Settings(max_streams=2, spares=4)) as pair:
            for turn in range(3):
                far = await pair.listener.open(f"r{turn}")
                near = await pair.dialer.accept()
                assert near.label == far.label
                await far.aclose()
                await near.aclose()


async def test_a_cut_link_breaks_every_stream_open_and_accept() -> None:
    with anyio.fail_after(5):
        async with a_mux_pair("inproc") as pair:
            assert pair.faults is not None
            near = await pair.dialer.open("s")
            await near.send(b"x")
            far = await pair.listener.accept()
            pair.faults.cut()
            with pytest.raises(anyio.BrokenResourceError):
                await near.receive()
            with pytest.raises(anyio.BrokenResourceError):
                await far.receive()
            with pytest.raises(anyio.BrokenResourceError):
                await pair.dialer.open("t")
            with pytest.raises(anyio.BrokenResourceError):
                await pair.listener.accept()


async def test_a_stalled_link_delivers_in_order_once_it_resumes() -> None:
    with anyio.fail_after(5):
        async with a_mux_pair("inproc") as pair:
            assert pair.faults is not None
            near = await pair.dialer.open("s")
            far = await pair.listener.accept()
            pair.faults.stall()
            for key in (b"1", b"2", b"3"):
                await near.send(key)
            with anyio.move_on_after(0.2):
                await far.receive()
                pytest.fail("a stalled link delivered")
            pair.faults.resume()
            got = bytearray()
            while len(got) < 3:
                got += await far.receive()
            assert got == b"123"
