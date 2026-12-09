from __future__ import annotations

import functools
import itertools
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
from pywire.sockets import Sockets, SocketsServer
from pywire.ssh import RelayOverSSH, UnixListenerOverSSH, UnixPathOverSSH


@dataclass(frozen=True, slots=True)
class MuxPair:
    dialer: Mux
    listener: Mux
    faults: Faults | None
    """Only the inproc link takes faults."""


Sever = Callable[[], Awaitable[None]]
"""Drop one side's link, or every lane it holds, without a goodbye."""

Serve = Callable[[Carrier, Sever], Awaitable[None]]
"""The listener's side of one carrier that arrived: it runs until it returns, and then the carrier closes."""


@dataclass(frozen=True, slots=True)
class Dialed:
    carrier: Carrier
    sever: Sever


Dial = Callable[[], AbstractAsyncContextManager[Dialed]]
Network = Callable[[Serve], AbstractAsyncContextManager[Dial]]
"""A listener that runs *serve* for each carrier that arrives, and a way to dial it, as often as wanted."""


@dataclass(frozen=True, slots=True)
class Pair:
    dialer: Carrier
    listener: Carrier
    sever_dialer: Sever
    sever_listener: Sever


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


async def _serve_mux(serve: Serve, link: anyio.abc.ByteStream, sever: Sever | None = None) -> None:
    async with Mux.over(link, Side.LISTENER) as mux:
        await serve(mux, sever or mux._link.aclose)


def _a_mux_network(link: str) -> Network:
    """Each dial makes a fresh link of one kind, with a mux at either end.

    The inproc link severs with `Faults.cut`, from either side: it breaks both
    ends at once and drops the bytes in flight, where a close lets the far side
    read what was buffered.
    """

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        async with anyio.create_task_group() as tasks:

            @asynccontextmanager
            async def dial() -> AsyncIterator[Dialed]:
                near, far, faults = await LINKS[link]()
                cut: Sever | None = None
                if faults is not None:

                    async def cut() -> None:
                        faults.cut()

                tasks.start_soon(_serve_mux, serve, far, cut)
                async with Mux.over(near, Side.DIALER) as mux:
                    yield Dialed(mux, cut or mux._link.aclose)

            yield dial
            tasks.cancel_scope.cancel()

    return make


@asynccontextmanager
async def _serving_arrivals(server: SocketsServer, serve: Serve) -> AsyncIterator[None]:
    async with anyio.create_task_group() as tasks:

        async def run(carrier: Sockets) -> None:
            try:
                await serve(carrier, carrier.close)
            finally:
                with anyio.CancelScope(shield=True):
                    await carrier.close()

        async def arrivals() -> None:
            while True:
                tasks.start_soon(run, await server.accept())

        tasks.start_soon(arrivals)
        yield
        tasks.cancel_scope.cancel()


@asynccontextmanager
async def _a_sockets_network(serve: Serve) -> AsyncIterator[Dial]:
    """Unix sockets on one host: each dial announces a carrier with a back socket of its own."""
    with tempfile.TemporaryDirectory() as where:
        far, names = f"{where}/listener", itertools.count()
        async with (
            SocketsServer.serving(await anyio.create_unix_listener(far), anyio.UNIXConnectable) as server,
            _serving_arrivals(server, serve),
        ):

            @asynccontextmanager
            async def dial() -> AsyncIterator[Dialed]:
                back = f"{where}/back-{next(names)}"
                async with Sockets.dialing(
                    await anyio.create_unix_listener(back), anyio.UNIXConnectable(far), back
                ) as carrier:
                    yield Dialed(carrier, carrier.close)

            yield dial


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
async def _a_relay_network(serve: Serve) -> AsyncIterator[Dial]:
    """Each dial is an SSH connection whose one exec channel runs `pywire.relay`, with the mux over it."""
    async with a_closed_openssh_server() as connect:
        with tempfile.TemporaryDirectory() as where:
            path = f"{where}/listener"
            async with await anyio.create_unix_listener(path) as unix, anyio.create_task_group() as tasks:
                tasks.start_soon(unix.serve, functools.partial(_serve_mux, serve))

                @asynccontextmanager
                async def dial() -> AsyncIterator[Dialed]:
                    async with connect() as connection:
                        link = await RelayOverSSH(connection, path, sys.executable).connect()
                        async with Mux.over(link, Side.DIALER) as mux:

                            async def sever() -> None:
                                connection.abort()

                            yield Dialed(mux, sever)

                yield dial
                tasks.cancel_scope.cancel()


def _an_ssh_network(server: Callable[[], AbstractAsyncContextManager[Connect]]) -> Network:
    """Each dial is an SSH connection: lanes go to the listener's socket, and come back through a fresh forward."""

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        async with server() as connect:
            with tempfile.TemporaryDirectory() as where:
                far, names = f"{where}/listener", itertools.count()
                async with (
                    SocketsServer.serving(await anyio.create_unix_listener(far), anyio.UNIXConnectable) as sockets,
                    _serving_arrivals(sockets, serve),
                ):

                    @asynccontextmanager
                    async def dial() -> AsyncIterator[Dialed]:
                        back = f"{where}/back-{next(names)}"
                        async with (
                            connect() as connection,
                            Sockets.dialing(
                                await UnixListenerOverSSH.create(connection, back),
                                UnixPathOverSSH(connection, far),
                                back,
                            ) as carrier,
                        ):

                            async def sever() -> None:
                                connection.abort()

                            yield Dialed(carrier, sever)

                    yield dial

    return make


CARRIERS: dict[str, Network] = {
    **{f"mux-{link}": _a_mux_network(link) for link in LINKS},
    "sockets-unix": _a_sockets_network,
    "ssh-asyncssh": _an_ssh_network(an_asyncssh_server),
    "ssh-openssh": _an_ssh_network(_an_openssh_server),
    "ssh-relay": _a_relay_network,
}


@pytest.fixture(params=list(LINKS))
def link(request: pytest.FixtureRequest) -> str:
    return request.param


@asynccontextmanager
async def a_pair(carrier: str) -> AsyncIterator[Pair]:
    """One dial of a carrier, and the carrier that arrived for it."""
    arrived_send, arrived_receive = anyio.create_memory_object_stream[tuple[Carrier, Sever]](1)
    done = anyio.Event()

    async def serve(listener: Carrier, sever: Sever) -> None:
        await arrived_send.send((listener, sever))
        await done.wait()

    async with CARRIERS[carrier](serve) as dial, dial() as dialed:
        listener, sever_listener = await arrived_receive.receive()
        try:
            yield Pair(dialed.carrier, listener, dialed.sever, sever_listener)
        finally:
            done.set()


@pytest.fixture(params=list(CARRIERS))
def carrier(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
