from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import anyio
import anyio.abc
import pytest

from pywire.inproc import Faults, pipe
from pywire.mux import Mux, Settings, Side


@dataclass(frozen=True, slots=True)
class Pair:
    dialer: Mux
    listener: Mux
    faults: Faults | None
    """Only the inproc link takes faults."""


async def _inproc() -> tuple[anyio.abc.ByteStream, anyio.abc.ByteStream, Faults | None]:
    a, b, faults = pipe()
    return a, b, faults


async def _unix() -> tuple[anyio.abc.ByteStream, anyio.abc.ByteStream, Faults | None]:
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    return await anyio.abc.UNIXSocketStream.from_socket(a), await anyio.abc.UNIXSocketStream.from_socket(b), None


async def _tcp() -> tuple[anyio.abc.ByteStream, anyio.abc.ByteStream, Faults | None]:
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    one = listener.listeners[0]
    assert isinstance(one, anyio.abc.SocketListener)
    port = one.extra(anyio.abc.SocketAttribute.local_port)
    async with listener:
        dialed = await anyio.connect_tcp("127.0.0.1", port)
        accepted = await one.accept()
    return dialed, accepted, None


LINKS = {"inproc": _inproc, "unix": _unix, "tcp": _tcp}


@asynccontextmanager
async def a_pair(link: str, settings: Settings | None = None) -> AsyncIterator[Pair]:
    near, far, faults = await LINKS[link]()
    async with AsyncExitStack() as stack:
        dialer = await stack.enter_async_context(Mux.over(near, Side.DIALER, settings))
        listener = await stack.enter_async_context(Mux.over(far, Side.LISTENER, settings))
        yield Pair(dialer, listener, faults)


@pytest.fixture(params=list(LINKS))
def link(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
