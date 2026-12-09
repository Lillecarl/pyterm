"""What a mux promises on every link."""

from __future__ import annotations

import os

import anyio
import pytest
from conftest import a_pair

from pywire.mux import Mux, MuxStream, Settings


async def read_all(stream: MuxStream) -> bytes:
    data = bytearray()
    while True:
        try:
            data += await stream.receive()
        except anyio.EndOfStream:
            return bytes(data)


async def test_a_stream_carries_its_label_and_bytes_both_ways(link: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(link) as pair:
            near = await pair.dialer.open("echo")
            await near.send(b"ping")
            far = await pair.listener.accept()
            assert far.label == "echo"
            assert await far.receive() == b"ping"
            await far.send(b"pong")
            assert await near.receive() == b"pong"


async def test_either_side_opens_streams(link: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(link) as pair:
            from_listener = await pair.listener.open("back")
            await from_listener.send(b"x")
            accepted = await pair.dialer.accept()
            assert (accepted.label, await accepted.receive()) == ("back", b"x")


async def test_eof_ends_the_peers_reading_after_the_data(link: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(link) as pair:
            near = await pair.dialer.open("file")
            await near.send(b"all of it")
            await near.send_eof()
            far = await pair.listener.accept()
            assert await read_all(far) == b"all of it"
            await far.send(b"still open this way")
            assert await near.receive() == b"still open this way"


async def test_a_message_larger_than_any_window_arrives_whole(link: str) -> None:
    payload = os.urandom(3 * 1024 * 1024 + 7)
    with anyio.fail_after(10):
        async with a_pair(link) as pair, anyio.create_task_group() as tasks:

            async def send() -> None:
                stream = await pair.dialer.open("big")
                await stream.send(payload)
                await stream.send_eof()

            tasks.start_soon(send)
            assert await read_all(await pair.listener.accept()) == payload


async def test_many_streams_interleave_without_mixing(link: str) -> None:
    count = 40
    payloads = {f"s{i}": os.urandom(100_000 + i) for i in range(count)}
    received: dict[str, bytes] = {}
    with anyio.fail_after(10):
        async with a_pair(link) as pair, anyio.create_task_group() as tasks:

            async def send(label: str) -> None:
                stream = await pair.dialer.open(label)
                await stream.send(payloads[label])
                await stream.send_eof()

            async def receive() -> None:
                stream = await pair.listener.accept()
                received[stream.label] = await read_all(stream)

            for label in payloads:
                tasks.start_soon(send, label)
                tasks.start_soon(receive)
    assert received == payloads


async def test_a_key_goes_around_a_stalled_file(link: str) -> None:
    """Nobody reads the file, and its sender waits; the keys still go through, both ways."""
    file_data = os.urandom(8 * 1024 * 1024)
    with anyio.fail_after(10):
        async with a_pair(link) as pair, anyio.create_task_group() as tasks:
            file = await pair.dialer.open("file")
            sent = anyio.Event()

            async def send_file() -> None:
                await file.send(file_data)
                await file.send_eof()
                sent.set()

            tasks.start_soon(send_file)
            far_file = await pair.listener.accept()

            keys = await pair.dialer.open("keys")
            for key in (b"a", b"b", b"c"):
                await keys.send(key)
            far_keys = await pair.listener.accept()
            got = bytearray()
            while len(got) < 3:
                got += await far_keys.receive()
            assert got == b"abc"
            await far_keys.send(b"echo")
            assert await keys.receive() == b"echo"
            assert await pair.dialer.ping() >= 0
            assert not sent.is_set()

            assert await read_all(far_file) == file_data
            await sent.wait()


async def test_a_reset_breaks_the_peers_stream(link: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(link) as pair:
            near = await pair.dialer.open("doomed")
            await near.send(b"x")
            far = await pair.listener.accept()
            await near.aclose()
            with pytest.raises(anyio.BrokenResourceError):
                while True:
                    await far.receive()


async def test_opens_past_the_pending_limit_are_refused(link: str) -> None:
    settings = Settings(pending_opens=2)
    with anyio.fail_after(5):
        async with a_pair(link, settings) as pair:
            streams = [await pair.dialer.open(f"s{i}") for i in range(4)]
            with pytest.raises(anyio.BrokenResourceError):
                await streams[3].receive()
            assert pair.listener.refused == 2
            assert (await pair.listener.accept()).label == "s0"


async def test_a_closed_mux_breaks_its_peers_streams(link: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(link) as pair:
            near = await pair.dialer.open("s")
            await near.send(b"x")
            far = await pair.listener.accept()
            assert await far.receive() == b"x"
            await _close(pair.dialer)
            with pytest.raises((anyio.BrokenResourceError, anyio.EndOfStream)):
                await far.receive()
            with pytest.raises(anyio.BrokenResourceError):
                await pair.listener.accept()


async def _close(mux: Mux) -> None:
    await mux._link.aclose()


async def test_a_cut_link_breaks_every_stream_and_accept() -> None:
    with anyio.fail_after(5):
        async with a_pair("inproc") as pair:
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


async def test_a_stalled_link_delivers_in_order_once_it_resumes() -> None:
    with anyio.fail_after(5):
        async with a_pair("inproc") as pair:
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
