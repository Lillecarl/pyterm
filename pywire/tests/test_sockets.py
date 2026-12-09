"""What the connection-per-lane carrier adds: a lane names itself in its first message."""

from __future__ import annotations

import tempfile

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

from pywire.framing import FramingError, frame, read_message
from pywire.inproc import pipe
from pywire.sockets import Settings, Sockets


async def test_messages_come_back_whole_however_the_bytes_split() -> None:
    with anyio.fail_after(5):
        near, far, _ = pipe(capacity=3)
        reader = BufferedByteReceiveStream(far)
        async with anyio.create_task_group() as tasks:

            async def send() -> None:
                await near.send(frame(b"one") + frame(b"") + frame(b"three"))
                await near.send_eof()

            tasks.start_soon(send)
            assert [await read_message(reader, 16) for _ in range(3)] == [b"one", b"", b"three"]
            with pytest.raises(anyio.EndOfStream):
                await read_message(reader, 16)


async def test_a_message_over_the_limit_is_refused() -> None:
    with anyio.fail_after(5):
        near, far, _ = pipe()
        await near.send(frame(b"x" * 17))
        with pytest.raises(FramingError):
            await read_message(BufferedByteReceiveStream(far), 16)


async def test_a_connection_that_never_names_its_lane_is_closed() -> None:
    settings = Settings(greeting_timeout=0.2)
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/listener"
        async with Sockets.serving(
            await anyio.create_unix_listener(path), anyio.UNIXConnectable(f"{where}/nobody"), settings
        ) as carrier:
            silent = await anyio.connect_unix(path)
            garbage = await anyio.connect_unix(path)
            await garbage.send(b"GET / HTTP/1.1\r\n\r\n")
            for stream in (silent, garbage):
                with pytest.raises((anyio.EndOfStream, anyio.BrokenResourceError)):
                    await stream.receive()
            assert carrier.refused == 2
