"""What a WebSocket server refuses, and how a dial fails."""

from __future__ import annotations

import collections
import contextlib
import socket
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
import anyio.abc
import pytest
from conftest import an_nginx
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Event,
    Ping,
    Pong,
    RejectConnection,
    Request,
    TextMessage,
)

from tether import websocket
from tether.framing import frame
from tether.tunnel import Messages
from tether.websocket import WebSocket, WebSocketServer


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


@dataclass
class RawClient:
    """The client's side of a WebSocket by hand, to send what tether never sends."""

    link: anyio.abc.ByteStream
    ws: WSConnection
    events: collections.deque[Event] = field(default_factory=collections.deque)

    async def send(self, event: Event) -> None:
        await self.link.send(self.ws.send(event))

    async def event(self) -> Event:
        while not self.events:
            self.ws.receive_data(await self.link.receive())
            self.events.extend(self.ws.events())
        return self.events.popleft()

    async def message(self) -> bytes:
        """One whole binary message, however many frames carry it."""
        data = b""
        while True:
            match await self.event():
                case BytesMessage(data=part, message_finished=finished):
                    data += part
                    if finished:
                        return data
                case other:
                    raise AssertionError("expected a binary message, got %r" % (other,))


@asynccontextmanager
async def a_raw_client() -> AsyncIterator[tuple[RawClient, WebSocket]]:
    """A raw client, and the server's side of the WebSocket it opened."""
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    near = await anyio.abc.UNIXSocketStream.from_socket(a)
    client = RawClient(near, WSConnection(ConnectionType.CLIENT))
    async with near:
        await client.send(Request(host="localhost", target=websocket.PATH, subprotocols=[websocket.SUBPROTOCOL]))
        async with await websocket.accepting(await anyio.abc.UNIXSocketStream.from_socket(b)) as server:
            assert isinstance(await client.event(), AcceptConnection)
            yield client, server


async def test_a_ping_gets_a_pong_and_a_pong_is_ignored() -> None:
    with anyio.fail_after(5):
        async with a_raw_client() as (client, server):
            await client.send(Ping(payload=b"are you there"))
            await client.send(Pong(payload=b"unasked"))
            await client.send(BytesMessage(data=b"data"))
            assert await server.receive() == b"data"
            answer = await client.event()
            assert isinstance(answer, Pong) and answer.payload == b"are you there"


async def test_a_ping_does_not_wait_on_a_blocked_send() -> None:
    """The mux's read path never waits on a send: a full link must not stall the reader at a ping."""
    big = b"x" * (4 << 20)
    with anyio.fail_after(5):
        async with a_raw_client() as (client, server), anyio.create_task_group() as tasks:
            tasks.start_soon(server.send, big)
            await anyio.wait_all_tasks_blocked()
            assert server._sending.locked(), "the send did not fill the link"
            await client.send(Ping(payload=b"are you there"))
            await client.send(BytesMessage(data=b"data"))
            with anyio.fail_after(1):
                assert await server.receive() == b"data"
            assert await client.message() == big
            answer = await client.event()
            assert isinstance(answer, Pong) and answer.payload == b"are you there"


async def test_text_breaks_the_socket() -> None:
    with anyio.fail_after(5):
        async with a_raw_client() as (client, server):
            await client.send(TextMessage(data="text"))
            with pytest.raises(anyio.BrokenResourceError, match="TextMessage"):
                await server.receive()


async def test_a_close_is_answered_and_ends_the_stream() -> None:
    with anyio.fail_after(5):
        async with a_raw_client() as (client, server):
            await client.send(CloseConnection(code=websocket.NORMAL_CLOSURE))
            with pytest.raises(anyio.EndOfStream):
                await server.receive()
            assert isinstance(await client.event(), CloseConnection)


async def test_each_websocket_message_is_one_grpc_message() -> None:
    """What lets an edge node move a carrier between a WebSocket and a tunnel call message by message."""
    with anyio.fail_after(5):
        async with a_raw_client() as (client, server):
            messages = Messages(server)
            for item in (b"one", b"", b"three" * 10_000):
                await messages.send(item)
                assert await client.message() == frame(item)
            await client.send(BytesMessage(data=frame(b"from the client")))
            assert await messages.receive() == b"from the client"


async def test_a_proxy_with_no_backend_fails_the_dial() -> None:
    """nginx answers 502 when nothing listens behind it, and the dial says so and closes its link."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with an_nginx(where) as front:
            link = await anyio.connect_unix(front)
            with pytest.raises(anyio.BrokenResourceError, match="HTTP status 502"):
                async with websocket.dialing(link, "localhost"):
                    pass
            with pytest.raises(anyio.ClosedResourceError):
                await link.send(b"x")


async def test_a_silent_server_times_the_dial_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websocket, "HANDSHAKE_WAIT", 0.1)
    with anyio.fail_after(5), tempfile.TemporaryDirectory() as where:
        async with await anyio.create_unix_listener(f"{where}/silent"):
            link = await anyio.connect_unix(f"{where}/silent")
            with pytest.raises(TimeoutError):
                await websocket.connecting(link, "localhost")
            with pytest.raises(anyio.ClosedResourceError):
                await link.send(b"x")
