"""A carrier in one WebSocket, for browsers and for proxies that pass WebSockets.

The mux inside travels as gRPC messages, as in a tunnel call, and each
message is one binary WebSocket message. An edge node can so move a carrier
between a WebSocket and a tunnel call message by message, without reading the
mux.

The handshake asks for `SUBPROTOCOL` at `PATH`; a server refuses anything
else. nginx passes the upgrade with `proxy_http_version 1.1` and the
`Upgrade` and `Connection` headers set, and resets a quiet socket after
`proxy_read_timeout`, 60 s by default, as it does a tunnel call.
"""

from __future__ import annotations

import collections
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final

import anyio
import anyio.abc
from wsproto import ConnectionType, WSConnection
from wsproto.connection import ConnectionState
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Event,
    Ping,
    Pong,
    RejectConnection,
    Request,
)
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

from tether.mux import LINK_ERRORS, Mux, RequestAttribute, Settings, Side
from tether.tunnel import Messages, MessageServer
from tether.wire import Headers

PATH: Final = "/tether.Mux/Socket"
SUBPROTOCOL: Final = "tether.mux"

HANDSHAKE_WAIT: Final = 10.0
"""How long either side waits for the handshake to finish. A session does not bound a redial, so the dialer must."""

CLOSE_WAIT: Final = 1.0
"""How long a close waits to send its close frame before it drops the link."""

NORMAL_CLOSURE: Final = 1000


class WebSocket(anyio.abc.ByteStream):
    """One open WebSocket: each send is one binary message, and a receive gives a message's bytes as they come.

    A message's edges are not kept: what is inside keeps its own.
    """

    def __init__(
        self, link: anyio.abc.ByteStream, ws: WSConnection, events: collections.deque[Event], requested: Headers
    ) -> None:
        self._link = link
        self.requested = tuple(requested)
        """The upgrade request's headers, as `RequestAttribute.headers` gives them. A client knows only its extras."""
        self._ws = ws
        self._events = events
        self._pending = b""
        # A receive answers pings and closes, so a send can come from either side's task.
        self._sending = anyio.Lock()
        self._pongs = bytearray()
        """Pongs a receive queued while a send held the link. That send writes them after its own."""

    @property
    def extra_attributes(self) -> Mapping[Any, Callable[[], Any]]:  # Any: anyio's own signature
        return {**self._link.extra_attributes, RequestAttribute.headers: lambda: self.requested}

    async def _send(self, event: Event) -> None:
        async with self._sending:
            try:
                out = self._ws.send(event)
            except LocalProtocolError as exc:
                raise anyio.ClosedResourceError from exc
            await self._link.send(out)
            await self._send_pongs()

    async def _send_pongs(self) -> None:
        """Write the queued pongs. The caller holds `_sending`."""
        while self._pongs:
            out, self._pongs = bytes(self._pongs), bytearray()
            await self._link.send(out)

    async def _pong(self, ping: Ping) -> None:
        """Answer *ping* without waiting on a send that holds the link: the mux's read path never waits on one."""
        try:
            self._pongs += self._ws.send(ping.response())
        except LocalProtocolError:
            # This side sent its close frame: a pong may not follow it.
            return
        try:
            self._sending.acquire_nowait()
        except anyio.WouldBlock:
            return
        try:
            await self._send_pongs()
        finally:
            self._sending.release()

    async def send(self, item: bytes) -> None:
        await self._send(BytesMessage(data=item))

    async def receive(self, max_bytes: int = 65536) -> bytes:
        while not self._pending:
            if not self._events:
                data = await self._link.receive()
                try:
                    self._ws.receive_data(data)
                except RemoteProtocolError as exc:
                    raise anyio.BrokenResourceError("the peer broke the WebSocket protocol") from exc
                self._events.extend(self._ws.events())
                continue
            match self._events.popleft():
                case BytesMessage(data=data):
                    self._pending = bytes(data)
                case Ping() as ping:
                    await self._pong(ping)
                case Pong():
                    # RFC 6455 allows a pong that answers nothing, as a one-way heartbeat.
                    pass
                case CloseConnection() as close:
                    if self._ws.state is ConnectionState.REMOTE_CLOSING:
                        with contextlib.suppress(*LINK_ERRORS):
                            await self._send(close.response())
                    raise anyio.EndOfStream
                case other:
                    raise anyio.BrokenResourceError("the peer sent %s, not bytes" % (type(other).__name__,))
        data, self._pending = self._pending[:max_bytes], self._pending[max_bytes:]
        return data

    async def send_eof(self) -> None:
        """Send a close frame. This side still receives until the peer's close frame comes back."""
        await self._send(CloseConnection(code=NORMAL_CLOSURE))

    async def aclose(self) -> None:
        if self._ws.state is ConnectionState.OPEN:
            with contextlib.suppress(*LINK_ERRORS), anyio.move_on_after(CLOSE_WAIT, shield=True):
                await self.send_eof()
        await self._link.aclose()


async def _handshake_step(link: anyio.abc.ByteStream, ws: WSConnection) -> collections.deque[Event]:
    """The events one more read of *link* gives."""
    try:
        ws.receive_data(await link.receive())
    except anyio.EndOfStream:
        raise anyio.BrokenResourceError("the link closed during the WebSocket handshake") from None
    return collections.deque(ws.events())


async def _closed_unless(handshake: Awaitable[WebSocket], link: anyio.abc.ByteStream) -> WebSocket:
    """The open WebSocket, which owns *link* from here; or *link* closed, if the handshake fails or runs out of time."""
    try:
        with anyio.fail_after(HANDSHAKE_WAIT):
            return await handshake
    except BaseException:
        with anyio.CancelScope(shield=True):
            await link.aclose()
        raise


async def connecting(link: anyio.abc.ByteStream, host: str, headers: Headers = ()) -> WebSocket:
    """Open a WebSocket to `PATH` on *link*. *host* goes in the request's Host header, and *headers* after it."""
    return await _closed_unless(_client_handshake(link, host, headers), link)


async def accepting(link: anyio.abc.ByteStream) -> WebSocket:
    """Take a WebSocket handshake on *link*; refuse one for another path or subprotocol."""
    return await _closed_unless(_server_handshake(link), link)


async def _client_handshake(link: anyio.abc.ByteStream, host: str, headers: Headers) -> WebSocket:
    ws = WSConnection(ConnectionType.CLIENT)
    request = Request(host=host, target=PATH, subprotocols=[SUBPROTOCOL], extra_headers=list(headers))
    await link.send(ws.send(request))
    try:
        while True:
            events = await _handshake_step(link, ws)
            while events:
                match events.popleft():
                    case AcceptConnection(subprotocol=subprotocol) if subprotocol == SUBPROTOCOL:
                        # Messages the server sent at once came in the same read.
                        return WebSocket(link, ws, events, headers)
                    case AcceptConnection(subprotocol=subprotocol):
                        raise anyio.BrokenResourceError("the server speaks %r, not %r" % (subprotocol, SUBPROTOCOL))
                    case RejectConnection(status_code=status):
                        raise anyio.BrokenResourceError("HTTP status %d" % (status,))
    except RemoteProtocolError as exc:
        raise anyio.BrokenResourceError("the server broke the WebSocket handshake") from exc


async def _server_handshake(link: anyio.abc.ByteStream) -> WebSocket:
    ws = WSConnection(ConnectionType.SERVER)
    try:
        while True:
            for event in await _handshake_step(link, ws):
                match event:
                    case Request(target=target, subprotocols=offered, extra_headers=headers) if (
                        target == PATH and SUBPROTOCOL in offered
                    ):
                        await link.send(ws.send(AcceptConnection(subprotocol=SUBPROTOCOL)))
                        # The accept starts the connection, which reads what came after the request.
                        return WebSocket(link, ws, collections.deque(ws.events()), headers)
                    case Request(target=target):
                        status = 400 if target == PATH else 404
                        await link.send(ws.send(RejectConnection(status_code=status)))
                        raise anyio.BrokenResourceError("refused a WebSocket for %s" % (target,))
    except RemoteProtocolError as exc:
        if exc.event_hint is not None:
            with contextlib.suppress(*LINK_ERRORS, LocalProtocolError):
                await link.send(ws.send(exc.event_hint))
        raise anyio.BrokenResourceError("the client broke the WebSocket handshake") from exc


@asynccontextmanager
async def dialing(
    link: anyio.abc.ByteStream, host: str, settings: Settings | None = None, headers: Headers = ()
) -> AsyncIterator[Mux]:
    """A carrier in one WebSocket over *link*, for the life of the block. Its upgrade request carries *headers*."""
    async with Mux.over(Messages(await connecting(link, host, headers)), Side.DIALER, settings) as mux:
        yield mux


class WebSocketServer(MessageServer):
    """Each connection that opens a WebSocket is a carrier."""

    async def _serve_link(self, link: anyio.abc.ByteStream) -> None:
        try:
            socket = await accepting(link)
        except LINK_ERRORS:
            self.refused += 1
            return
        await self._offer(socket)
