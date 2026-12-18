"""What an edge does that the carrier suite cannot see: message edges, and an upstream that will not open."""

from __future__ import annotations

import functools
import socket
import tempfile

import anyio
import anyio.abc
import pytest
from test_websocket import _to_the_end, a_raw_client

from tether import edge, websocket
from tether.framing import frame
from tether.mux import Headers
from tether.tunnel import TunnelServer
from tether.websocket import WebSocketServer


async def _a_socket_pair() -> tuple[anyio.abc.UNIXSocketStream, anyio.abc.UNIXSocketStream]:
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    return await anyio.abc.UNIXSocketStream.from_socket(a), await anyio.abc.UNIXSocketStream.from_socket(b)


async def test_a_message_that_arrives_in_pieces_leaves_as_one_websocket_message() -> None:
    near, far = await _a_socket_pair()
    message = frame(b"m" * 100_000) + frame(b"second")
    with anyio.fail_after(5):
        async with near, a_raw_client() as (client, server), anyio.create_task_group() as tasks:
            tasks.start_soon(edge.bridge, far, server)
            for start in range(0, len(message), 7_000):
                await near.send(message[start : start + 7_000])
            assert await client.message() == frame(b"m" * 100_000)
            assert await client.message() == frame(b"second")
            tasks.cancel_scope.cancel()


async def test_one_side_ending_leaves_the_other_linger_then_closes_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "LINGER", 0.1)
    down_near, down_far = await _a_socket_pair()
    up_near, up_far = await _a_socket_pair()
    with anyio.fail_after(5):
        async with down_near, up_far, anyio.create_task_group() as tasks:
            tasks.start_soon(edge.bridge, down_far, up_near)
            await down_near.send(frame(b"bye"))
            await down_near.send_eof()
            assert await _to_the_end(up_far) == frame(b"bye")
            # The up side never ends, so only the linger ends the bridge, which closes the down side too.
            assert await _to_the_end(down_near) == b""


async def test_an_upstream_that_will_not_open_closes_only_its_carrier() -> None:
    opened = 0

    async def opener(headers: Headers) -> anyio.abc.ByteStream:
        nonlocal opened
        opened += 1
        raise anyio.BrokenResourceError("no upstream")

    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/ws"
        async with (
            WebSocketServer.serving(await anyio.create_unix_listener(path)) as server,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(edge.serve, server, opener)
            for _ in range(2):
                link = await anyio.connect_unix(path)
                carrier = await websocket.connecting(link, "localhost")
                with pytest.raises(anyio.EndOfStream):
                    await carrier.receive()
                await carrier.aclose()
            assert opened == 2
            tasks.cancel_scope.cancel()


async def test_an_upstream_too_slow_to_open_closes_its_carrier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "OPEN_WAIT", 0.1)

    async def opener(headers: Headers) -> anyio.abc.ByteStream:
        await anyio.sleep_forever()
        raise AssertionError

    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/ws"
        async with (
            WebSocketServer.serving(await anyio.create_unix_listener(path)) as server,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(edge.serve, server, opener)
            async with await anyio.connect_unix(path) as link:
                await websocket.connecting(link, "localhost")
                assert (await _to_the_end(link)).startswith(b"\x88")
            tasks.cancel_scope.cancel()


async def test_a_tunnel_upstream_that_restarts_is_dialed_again() -> None:
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/up"
        connect = functools.partial(anyio.connect_unix, path)
        async with edge.TunnelOpener.running(connect, edge.Redial(delay=0.01)) as opener:
            for _ in range(2):
                async with TunnelServer.serving(await anyio.create_unix_listener(path)) as server:
                    async with await opener() as call, await server.accept_stream() as arrived:
                        await call.send(frame(b"hi"))
                        assert await arrived.receive() == frame(b"hi")


async def test_a_silent_tunnel_upstream_is_dialed_again() -> None:
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/up"
        settings = edge.Redial(delay=0.01, heartbeat=0.05, heartbeat_timeout=0.1)
        async with (
            await anyio.create_unix_listener(path) as listener,
            edge.TunnelOpener.running(functools.partial(anyio.connect_unix, path), settings) as opener,
        ):
            async with await listener.accept():
                async with await listener.accept():
                    assert isinstance(opener.last_failure, TimeoutError)
