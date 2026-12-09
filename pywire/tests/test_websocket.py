"""What a WebSocket server refuses, and how a dial fails."""

from __future__ import annotations

import contextlib
import tempfile

import anyio
import anyio.abc
import pytest
from conftest import an_nginx
from wsproto import ConnectionType, WSConnection
from wsproto.events import RejectConnection, Request

from pywire import websocket
from pywire.websocket import WebSocketServer


async def _to_the_end(link: anyio.abc.ByteStream) -> bytes:
    """What *link* carries until the server closes it, which it does after it counts the refusal."""
    got = b""
    with contextlib.suppress(anyio.EndOfStream):
        while True:
            got += await link.receive()
    return got


async def test_a_request_that_is_not_a_websocket_is_refused() -> None:
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/ws"
        async with WebSocketServer.serving(await anyio.create_unix_listener(path)) as server:
            async with await anyio.connect_unix(path) as link:
                await link.send(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                assert (await _to_the_end(link)).startswith(b"HTTP/1.1 4")
            assert server.refused == 1


@pytest.mark.parametrize(
    ("target", "subprotocols", "status"),
    [
        pytest.param("/elsewhere", [websocket.SUBPROTOCOL], 404, id="path"),
        pytest.param(websocket.PATH, ["chat"], 400, id="subprotocol"),
    ],
)
async def test_a_websocket_for_something_else_is_refused(target: str, subprotocols: list[str], status: int) -> None:
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        path = f"{where}/ws"
        async with WebSocketServer.serving(await anyio.create_unix_listener(path)) as server:
            async with await anyio.connect_unix(path) as link:
                ws = WSConnection(ConnectionType.CLIENT)
                await link.send(ws.send(Request(host="localhost", target=target, subprotocols=subprotocols)))
                ws.receive_data(await _to_the_end(link))
                [answer] = [event for event in ws.events() if isinstance(event, RejectConnection)]
                assert answer.status_code == status
            assert server.refused == 1


async def test_a_proxy_with_no_backend_fails_the_dial() -> None:
    """nginx answers 502 when nothing listens behind it, and the dial says so."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with an_nginx(where) as front:
            with pytest.raises(anyio.BrokenResourceError, match="HTTP status 502"):
                async with websocket.dialing(await anyio.connect_unix(front), "localhost"):
                    pass
