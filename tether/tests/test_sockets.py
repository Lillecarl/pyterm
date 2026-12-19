"""What the connection-per-lane carrier adds: a lane names itself in its first message."""

from __future__ import annotations

import contextlib
import tempfile

import anyio
import msgspec
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

from tether.framing import read_message
from tether.inproc import pipe
from tether.sockets import BackDirectory, Greeting, Settings, Sockets, SocketsServer
from tether.wire import FramingError, frame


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


async def test_a_cancelled_read_loses_no_bytes() -> None:
    """Reads cut short at every stage of a message, prefix included, still yield every message whole."""
    with anyio.fail_after(5):
        near, far, _ = pipe(capacity=3)
        reader = BufferedByteReceiveStream(far)
        messages = [b"m%d" % (number,) * 7 for number in range(20)]
        got: list[bytes] = []
        async with anyio.create_task_group() as tasks:

            async def send() -> None:
                for message in messages:
                    await near.send(frame(message))
                    await anyio.sleep(0.001)
                await near.send_eof()

            tasks.start_soon(send)
            cancelled = 0
            while True:
                with anyio.move_on_after(0.0005) as scope:
                    try:
                        got.append(await read_message(reader, 1024))
                    except anyio.EndOfStream:
                        break
                cancelled += scope.cancelled_caught
        assert got == messages
        assert cancelled > 0


async def test_a_message_over_the_limit_is_refused() -> None:
    with anyio.fail_after(5):
        near, far, _ = pipe()
        await near.send(frame(b"x" * 17))
        with pytest.raises(FramingError):
            await read_message(BufferedByteReceiveStream(far), 16)


async def test_a_connection_that_never_names_a_live_carrier_is_closed() -> None:
    settings = Settings(greeting_timeout=0.2)
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/listener"
        async with SocketsServer.serving(
            await anyio.create_unix_listener(path), BackDirectory(f"{where}/backs"), settings
        ) as server:
            silent = await anyio.connect_unix(path)
            garbage = await anyio.connect_unix(path)
            await garbage.send(b"GET / HTTP/1.1\r\n\r\n")
            stranger = await anyio.connect_unix(path)
            await stranger.send(frame(msgspec.msgpack.encode(Greeting("nobody", "lane"))))
            for stream in (silent, garbage, stranger):
                with pytest.raises((anyio.EndOfStream, anyio.BrokenResourceError)):
                    await stream.receive()
            assert server.refused == 3


async def _a_back_directory(where: str) -> BackDirectory:
    backs = BackDirectory(f"{where}/backs")
    await anyio.Path(backs.path).mkdir()
    return backs


async def test_a_dialer_that_goes_takes_its_carrier_and_its_back_socket_with_it() -> None:
    """The server keeps a carrier while its link is up, and one dialer's loss leaves the others alone.

    OpenSSH leaves a forward's socket file behind, so the server removes it.
    """
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path, backs = f"{where}/listener", await _a_back_directory(where)
        async with SocketsServer.serving(await anyio.create_unix_listener(path), backs) as server:

            async def dialing(name: str) -> contextlib.AbstractAsyncContextManager[Sockets]:
                listener = await anyio.create_unix_listener(f"{backs.path}/{name}")
                return Sockets.dialing(listener, anyio.UNIXConnectable(path), name)

            async with await dialing("staying") as staying:
                async with await dialing("going") as going:
                    first, second = await server.accept(), await server.accept()
                    assert {first.ident, second.ident} == {staying.ident, going.ident}
                    gone = first if first.ident == going.ident else second
                with pytest.raises(anyio.BrokenResourceError):
                    await gone.accept()
                assert set(server.carriers) == {staying.ident}
                assert [entry.name async for entry in anyio.Path(backs.path).iterdir()] == ["staying"]


ANNOUNCE_ERRORS = (anyio.EndOfStream, anyio.IncompleteRead, anyio.BrokenResourceError)
"""What a dialer whose announce the server refused sees: the connection closes with no welcome."""


@pytest.mark.parametrize("back", ["", ".", "..", "../listener", "sub/name", "na\0me"])
async def test_a_back_outside_the_directory_is_refused(back: str) -> None:
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path, backs = f"{where}/listener", await _a_back_directory(where)
        async with SocketsServer.serving(await anyio.create_unix_listener(path), backs) as server:
            listener = await anyio.create_unix_listener(f"{where}/mine")
            with pytest.raises(ANNOUNCE_ERRORS):
                async with Sockets.dialing(listener, anyio.UNIXConnectable(path), back):
                    pass
            assert server.refused == 1


async def test_a_back_another_carrier_holds_is_refused() -> None:
    """Else the second carrier's close would remove the first one's socket file."""
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path, backs = f"{where}/listener", await _a_back_directory(where)
        async with SocketsServer.serving(await anyio.create_unix_listener(path), backs) as server:
            first = await anyio.create_unix_listener(f"{backs.path}/taken")
            async with Sockets.dialing(first, anyio.UNIXConnectable(path), "taken"):
                second = await anyio.create_unix_listener(f"{where}/elsewhere")
                with pytest.raises(ANNOUNCE_ERRORS):
                    async with Sockets.dialing(second, anyio.UNIXConnectable(path), "taken"):
                        pass
                assert server.refused == 1
                assert await anyio.Path(backs.path, "taken").exists()
