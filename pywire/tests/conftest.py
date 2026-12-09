from __future__ import annotations

import socket
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import anyio
import anyio.abc
import pytest
from ssh_servers import SSHD, Connect, an_asyncssh_server, an_openssh_server

from pywire.carrier import Carrier
from pywire.inproc import Faults, pipe
from pywire.mux import Mux, Settings, Side
from pywire.sockets import Sockets
from pywire.ssh import RelayOverSSH, UnixListenerOverSSH, UnixPathOverSSH


@dataclass(frozen=True, slots=True)
class MuxPair:
    dialer: Mux
    listener: Mux
    faults: Faults | None
    """Only the inproc link takes faults."""


@dataclass(frozen=True, slots=True)
class Pair:
    dialer: Carrier
    listener: Carrier
    sever_dialer: Callable[[], Awaitable[None]]
    """Drop the dialer's link, or every lane it holds, without a goodbye."""
    sever_listener: Callable[[], Awaitable[None]]
    """The same from the listener's side."""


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
async def a_mux_pair(link: str, settings: Settings | None = None) -> AsyncIterator[MuxPair]:
    near, far, faults = await LINKS[link]()
    async with AsyncExitStack() as stack:
        dialer = await stack.enter_async_context(Mux.over(near, Side.DIALER, settings))
        listener = await stack.enter_async_context(Mux.over(far, Side.LISTENER, settings))
        yield MuxPair(dialer, listener, faults)


def _a_mux_carrier(link: str) -> Callable[[], AbstractAsyncContextManager[Pair]]:
    @asynccontextmanager
    async def make() -> AsyncIterator[Pair]:
        async with a_mux_pair(link) as pair:
            yield Pair(pair.dialer, pair.listener, pair.dialer._link.aclose, pair.listener._link.aclose)

    return make


@asynccontextmanager
async def _a_sockets_pair() -> AsyncIterator[Pair]:
    with tempfile.TemporaryDirectory() as where:
        near, far = f"{where}/dialer", f"{where}/listener"
        async with (
            Sockets.serving(await anyio.create_unix_listener(near), anyio.UNIXConnectable(far)) as dialer,
            Sockets.serving(await anyio.create_unix_listener(far), anyio.UNIXConnectable(near)) as listener,
        ):
            yield Pair(dialer, listener, dialer.close, listener.close)


@asynccontextmanager
async def _an_openssh_server(config: Sequence[str] = ()) -> AsyncIterator[Connect]:
    if not SSHD:
        pytest.skip("PYWIRE_SSHD names no sshd; checks.pywire-unit sets it")
    with tempfile.TemporaryDirectory() as where:
        async with an_openssh_server(anyio.Path(where), config) as connect:
            yield connect


def a_closed_openssh_server() -> AbstractAsyncContextManager[Connect]:
    """A real sshd that refuses every forward, and still runs a command."""
    return _an_openssh_server(["DisableForwarding yes"])


@asynccontextmanager
async def _a_relay_carrier() -> AsyncIterator[Pair]:
    """One exec channel runs `pywire.relay` to the listener's socket, and the mux goes over it."""
    async with a_closed_openssh_server() as connect, connect() as connection:
        with tempfile.TemporaryDirectory() as where:
            path = f"{where}/listener"
            async with await anyio.create_unix_listener(path) as unix:
                link = await RelayOverSSH(connection, path, sys.executable).connect()
                accepted = await unix.accept()
            async with (
                Mux.over(link, Side.DIALER) as dialer,
                Mux.over(accepted, Side.LISTENER) as listener,
            ):

                async def sever() -> None:
                    connection.abort()

                yield Pair(dialer, listener, sever, listener._link.aclose)


def _an_ssh_carrier(
    server: Callable[[], AbstractAsyncContextManager[Connect]],
) -> Callable[[], AbstractAsyncContextManager[Pair]]:
    """The dialer reaches the listener's socket through SSH; the listener's lanes come back through a forward."""

    @asynccontextmanager
    async def make() -> AsyncIterator[Pair]:
        async with server() as connect, connect() as connection:
            with tempfile.TemporaryDirectory() as where:
                far, back = f"{where}/listener", f"{where}/back"
                async with (
                    Sockets.serving(await anyio.create_unix_listener(far), anyio.UNIXConnectable(back)) as listener,
                    Sockets.serving(
                        await UnixListenerOverSSH.create(connection, back), UnixPathOverSSH(connection, far)
                    ) as dialer,
                ):

                    async def sever() -> None:
                        connection.abort()

                    yield Pair(dialer, listener, sever, listener.close)

    return make


CARRIERS: dict[str, Callable[[], AbstractAsyncContextManager[Pair]]] = {
    **{f"mux-{link}": _a_mux_carrier(link) for link in LINKS},
    "sockets-unix": _a_sockets_pair,
    "ssh-asyncssh": _an_ssh_carrier(an_asyncssh_server),
    "ssh-openssh": _an_ssh_carrier(_an_openssh_server),
    "ssh-relay": _a_relay_carrier,
}


@pytest.fixture(params=list(LINKS))
def link(request: pytest.FixtureRequest) -> str:
    return request.param


def a_pair(carrier: str) -> AbstractAsyncContextManager[Pair]:
    return CARRIERS[carrier]()


@pytest.fixture(params=list(CARRIERS))
def carrier(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
