"""What every carrier promises: the contract in `pywire.carrier`."""

from __future__ import annotations

import os

import anyio
import pytest
from conftest import a_pair

from pywire.carrier import Lane


async def read_all(lane: Lane) -> bytes:
    data = bytearray()
    while True:
        try:
            data += await lane.receive()
        except anyio.EndOfStream:
            return bytes(data)


async def test_a_lane_carries_its_label_and_bytes_both_ways(carrier: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(carrier) as pair:
            near = await pair.dialer.open("echo")
            await near.send(b"ping")
            far = await pair.listener.accept()
            assert far.label == "echo"
            assert await far.receive() == b"ping"
            await far.send(b"pong")
            assert await near.receive() == b"pong"


async def test_either_side_opens_lanes(carrier: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(carrier) as pair:
            from_listener = await pair.listener.open("back")
            await from_listener.send(b"x")
            accepted = await pair.dialer.accept()
            assert (accepted.label, await accepted.receive()) == ("back", b"x")


async def test_eof_ends_the_peers_reading_after_the_data(carrier: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(carrier) as pair:
            near = await pair.dialer.open("file")
            await near.send(b"all of it")
            await near.send_eof()
            far = await pair.listener.accept()
            assert await read_all(far) == b"all of it"
            await far.send(b"still open this way")
            assert await near.receive() == b"still open this way"


async def test_a_message_larger_than_any_window_arrives_whole(carrier: str) -> None:
    payload = os.urandom(3 * 1024 * 1024 + 7)
    with anyio.fail_after(10):
        async with a_pair(carrier) as pair, anyio.create_task_group() as tasks:

            async def send() -> None:
                lane = await pair.dialer.open("big")
                await lane.send(payload)
                await lane.send_eof()

            tasks.start_soon(send)
            assert await read_all(await pair.listener.accept()) == payload


async def test_many_lanes_interleave_without_mixing(carrier: str) -> None:
    count = 40
    payloads = {f"s{i}": os.urandom(100_000 + i) for i in range(count)}
    received: dict[str, bytes] = {}
    with anyio.fail_after(10):
        async with a_pair(carrier) as pair, anyio.create_task_group() as tasks:

            async def send(label: str) -> None:
                lane = await pair.dialer.open(label)
                await lane.send(payloads[label])
                await lane.send_eof()

            async def receive() -> None:
                lane = await pair.listener.accept()
                received[lane.label] = await read_all(lane)

            for label in payloads:
                tasks.start_soon(send, label)
                tasks.start_soon(receive)
    assert received == payloads


async def test_a_key_goes_around_a_stalled_file(carrier: str) -> None:
    """Nobody reads the file, and its sender waits; the keys still go through, both ways."""
    file_data = os.urandom(8 * 1024 * 1024)
    with anyio.fail_after(10):
        async with a_pair(carrier) as pair, anyio.create_task_group() as tasks:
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
            assert not sent.is_set()

            assert await read_all(far_file) == file_data
            await sent.wait()


async def test_closing_a_lane_early_ends_the_peers_reading(carrier: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(carrier) as pair:
            near = await pair.dialer.open("doomed")
            await near.send(b"x")
            far = await pair.listener.accept()
            await near.aclose()
            with pytest.raises((anyio.BrokenResourceError, anyio.EndOfStream)):
                while True:
                    await far.receive()


@pytest.mark.parametrize("cut", ["dialer", "listener"])
async def test_a_lost_link_ends_the_peers_lanes(carrier: str, cut: str) -> None:
    with anyio.fail_after(5):
        async with a_pair(carrier) as pair:
            near = await pair.dialer.open("s")
            await near.send(b"x")
            far = await pair.listener.accept()
            assert await far.receive() == b"x"
            if cut == "dialer":
                await pair.sever_dialer()
                survivor = far
            else:
                await pair.sever_listener()
                survivor = near
            with pytest.raises((anyio.BrokenResourceError, anyio.EndOfStream)):
                await survivor.receive()
