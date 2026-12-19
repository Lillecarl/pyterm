from __future__ import annotations

import datetime
import functools
import itertools
import os
import socket
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Literal, get_args

import anyio
import anyio.abc
import pytest
from aioquic.quic.configuration import QuicConfiguration
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from ssh_servers import SSHD, Connect, an_asyncssh_server, an_openssh_server

from tether import calls, edge, quic, ssh, tunnel, websocket, webtransport
from tether.carrier import Carrier
from tether.inproc import Faults, pipe
from tether.mux import Mux, Settings, Side
from tether.sockets import BackDirectory, Sockets, SocketsServer
from tether.ssh import FarSide
from tether.wire import Headers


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
            async with carrier:
                await serve(carrier, carrier.close)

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
        far, backs, names = f"{where}/listener", f"{where}/backs", itertools.count()
        await anyio.Path(backs).mkdir()
        async with (
            SocketsServer.serving(await anyio.create_unix_listener(far), BackDirectory(backs)) as server,
            _serving_arrivals(server, serve),
        ):

            @asynccontextmanager
            async def dial() -> AsyncIterator[Dialed]:
                back = f"back-{next(names)}"
                async with Sockets.dialing(
                    await anyio.create_unix_listener(f"{backs}/{back}"), anyio.UNIXConnectable(far), back
                ) as carrier:
                    yield Dialed(carrier, carrier.close)

            yield dial


@asynccontextmanager
async def _an_openssh_server(config: Sequence[str] = ()) -> AsyncIterator[Connect]:
    if not SSHD:
        pytest.skip("TETHER_SSHD names no sshd; checks.tether-unit sets it")
    with tempfile.TemporaryDirectory() as where:
        async with an_openssh_server(anyio.Path(where), config) as connect:
            yield connect


def a_closed_openssh_server() -> AbstractAsyncContextManager[Connect]:
    """A real sshd that refuses every forward, and still runs a command."""
    return _an_openssh_server(["DisableForwarding yes"])


def _an_ssh_network(server: Callable[[], AbstractAsyncContextManager[Connect]]) -> Network:
    """Each dial is an SSH connection, and `ssh.dialing` picks the way: forwards if the server allows them, else the relay.

    The far side listens both ways, as a real one would.
    """

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        async with server() as connect:
            with tempfile.TemporaryDirectory() as where:
                far = FarSide(f"{where}/sockets", f"{where}/mux", f"{where}/backs", sys.executable)
                await anyio.Path(far.backs).mkdir()
                async with (
                    SocketsServer.serving(
                        await anyio.create_unix_listener(far.sockets), BackDirectory(far.backs)
                    ) as sockets,
                    _serving_arrivals(sockets, serve),
                    await anyio.create_unix_listener(far.mux) as unix,
                    anyio.create_task_group() as tasks,
                ):
                    tasks.start_soon(unix.serve, functools.partial(_serve_mux, serve))

                    @asynccontextmanager
                    async def dial() -> AsyncIterator[Dialed]:
                        async with (
                            connect() as connection,
                            ssh.dialing(connection, far) as carrier,
                        ):

                            async def sever() -> None:
                                connection.abort()

                            yield Dialed(carrier, sever)

                    yield dial
                    tasks.cancel_scope.cancel()

    return make


NGINX = os.environ.get("TETHER_NGINX", "")

NGINX_CONF = """
daemon off;
master_process off;
pid {where}/nginx.pid;
error_log stderr warn;
events {{}}
http {{
    access_log off;
    client_body_temp_path {where}/body;
    proxy_temp_path {where}/proxy;
    fastcgi_temp_path {where}/fastcgi;
    uwsgi_temp_path {where}/uwsgi;
    scgi_temp_path {where}/scgi;
    client_max_body_size 0;
    client_body_timeout {timeout};
    grpc_read_timeout {timeout};
    grpc_send_timeout {timeout};
    proxy_read_timeout {timeout};
    proxy_send_timeout {timeout};
    upstream grpc_backends {{
        hash $http_tether_session consistent;
        {grpc_servers}
    }}
    upstream ws_backends {{
        hash $http_tether_session consistent;
        {ws_servers}
    }}
    server {{
        listen unix:{where}/front;
        http2 on;
        location / {{ grpc_pass grpc://grpc_backends; }}
        location = {websocket} {{
            proxy_pass http://ws_backends;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection upgrade;
        }}
    }}
    {quic}
}}
"""

NGINX_QUIC = """
    server {{
        listen 127.0.0.1:{port} quic;
        ssl_certificate {where}/certificate.pem;
        ssl_certificate_key {where}/key.pem;
        location / {{ grpc_pass grpc://grpc_backends; }}
    }}
"""


def needs_nginx() -> None:
    if not NGINX:
        pytest.skip("TETHER_NGINX names no nginx; checks.tether-unit sets it")


@asynccontextmanager
async def an_nginx(
    where: str, timeout: str = "1h", quic_port: int | None = None, backends: int = 1
) -> AsyncIterator[str]:
    """nginx from `where/front`, configured as a deployment has to be: gRPC to `where/back`, WebSockets to `where/ws`.

    With *backends* over one, each kind has that many, at `behind`'s paths, and
    nginx hashes `tether-session` to pick one, as a deployment with more than one
    backend has to. *timeout* is how long a call or a WebSocket may stay quiet, each way. With
    *quic_port*, nginx also takes HTTP/3 on that UDP port of 127.0.0.1, with
    `a_certificate`, and passes its gRPC calls to `where/back` too.
    """
    needs_nginx()
    quic = ""
    if quic_port is not None:
        certificate, key = a_certificate()
        await anyio.Path(f"{where}/certificate.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        await anyio.Path(f"{where}/key.pem").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        quic = NGINX_QUIC.format(where=where, port=quic_port)
    conf = NGINX_CONF.format(
        where=where,
        timeout=timeout,
        websocket=websocket.PATH,
        quic=quic,
        grpc_servers=" ".join(f"server unix:{behind(where, 'tunnel', n)};" for n in range(backends)),
        ws_servers=" ".join(f"server unix:{behind(where, 'websocket', n)};" for n in range(backends)),
    )
    await anyio.Path(f"{where}/nginx.conf").write_text(conf)
    command = [NGINX, "-e", "stderr", "-p", where, "-c", f"{where}/nginx.conf"]
    async with await anyio.open_process(command, stdout=None, stderr=None) as nginx:
        try:
            # nginx tells nobody when it listens, so knock until it answers.
            with anyio.fail_after(10):
                while True:
                    try:
                        await (await anyio.connect_unix(f"{where}/front")).aclose()
                        break
                    except OSError:
                        await anyio.sleep(0.02)
            yield f"{where}/front"
        finally:
            nginx.terminate()


MessageKind = Literal["tunnel", "websocket"]

SERVER: dict[MessageKind, type[tunnel.MessageServer]] = {
    "tunnel": tunnel.TunnelServer,
    "websocket": websocket.WebSocketServer,
}
BACK: dict[MessageKind, str] = {"tunnel": "back", "websocket": "ws"}
"""The socket behind nginx's location for each kind, under `an_nginx`'s *where*."""


def behind(where: str, kind: MessageKind, backend: int = 0) -> str:
    """The socket of *kind*'s backend number *backend* behind `an_nginx`."""
    return f"{where}/{BACK[kind]}" + (f"-{backend}" if backend else "")


def message_dialing(
    kind: MessageKind, link: anyio.abc.ByteStream, headers: Headers = ()
) -> AbstractAsyncContextManager[Mux]:
    match kind:
        case "tunnel":
            return tunnel.dialing(link, headers=headers)
        case "websocket":
            return websocket.dialing(link, "localhost", headers=headers)


def _a_dial(kind: MessageKind, path: str) -> Dial:
    @asynccontextmanager
    async def dial() -> AsyncIterator[Dialed]:
        link = await anyio.connect_unix(path)
        async with message_dialing(kind, link) as mux:
            yield Dialed(mux, link.aclose)

    return dial


async def _serve_arrivals(server: tunnel.MessageServer, serve: Serve, tasks: anyio.abc.TaskGroup) -> None:
    async def run(arrival: AbstractAsyncContextManager[Mux]) -> None:
        async with arrival as mux:
            await serve(mux, mux._link.aclose)

    while True:
        tasks.start_soon(run, await server.accept())


def a_message_network(kind: MessageKind, proxied: bool, timeout: str = "1h") -> Network:
    """Each dial is a tunnel call or a WebSocket on a unix socket of its own, straight to the server or through nginx."""

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        if proxied:
            needs_nginx()
        with tempfile.TemporaryDirectory() as where:
            async with (
                SERVER[kind].serving(await anyio.create_unix_listener(f"{where}/{BACK[kind]}")) as server,
                anyio.create_task_group() as tasks,
                AsyncExitStack() as stack,
            ):
                back = f"{where}/{BACK[kind]}"
                front = await stack.enter_async_context(an_nginx(where, timeout)) if proxied else back
                tasks.start_soon(_serve_arrivals, server, serve, tasks)
                yield _a_dial(kind, front)
                tasks.cancel_scope.cancel()

    return make


@asynccontextmanager
async def an_opener(kind: MessageKind, path: str) -> AsyncIterator[edge.Opener]:
    """Opens streams of *kind* to *path*: tunnel calls on one link, or a WebSocket on a link each."""
    match kind:
        case "tunnel":
            async with edge.TunnelOpener.running(functools.partial(anyio.connect_unix, path)) as opener:
                yield opener
        case "websocket":

            async def open_websocket(headers: Headers) -> anyio.abc.ByteStream:
                return await websocket.connecting(await anyio.connect_unix(path), "localhost", headers)

            yield open_websocket


def an_edge_network(down: MessageKind, proxied: bool) -> Network:
    """Each dial is a *down* carrier to an edge, which carries it on as the other kind to the server.

    Through nginx both hops cross it: the two kinds have a location each, so the
    edge listens behind one and the server behind the other.
    """
    up: MessageKind = "websocket" if down == "tunnel" else "tunnel"

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        if proxied:
            needs_nginx()
        with tempfile.TemporaryDirectory() as where:
            async with (
                SERVER[up].serving(await anyio.create_unix_listener(f"{where}/{BACK[up]}")) as server,
                SERVER[down].serving(await anyio.create_unix_listener(f"{where}/{BACK[down]}")) as edge_server,
                anyio.create_task_group() as tasks,
                AsyncExitStack() as stack,
            ):
                front = await stack.enter_async_context(an_nginx(where)) if proxied else None
                opener = await stack.enter_async_context(an_opener(up, front or f"{where}/{BACK[up]}"))
                tasks.start_soon(edge.serve, edge_server, opener)
                tasks.start_soon(_serve_arrivals, server, serve, tasks)
                yield _a_dial(down, front or f"{where}/{BACK[down]}")
                tasks.cancel_scope.cancel()

    return make


@functools.cache
def a_certificate() -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """A self-signed certificate for localhost, which the test's clients trust."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return certificate, key


def quic_client() -> QuicConfiguration:
    certificate, _ = a_certificate()
    return QuicConfiguration(server_name="localhost", cadata=certificate.public_bytes(serialization.Encoding.PEM))


def quic_server() -> QuicConfiguration:
    certificate, key = a_certificate()
    return QuicConfiguration(is_client=False, certificate=certificate, private_key=key)


@asynccontextmanager
async def a_quic_server[S: quic.Server](
    kind: type[S], settings: quic.Settings | None = None
) -> AsyncIterator[tuple[S, int]]:
    """A server of *kind* on a UDP port of 127.0.0.1, and the port."""
    udp = await anyio.create_udp_socket(local_host="127.0.0.1")
    port = udp.extra(anyio.abc.SocketAttribute.local_port)
    async with kind.serving(udp, quic_server(), settings) as server:
        yield server, port


def a_webtransport_server(
    settings: webtransport.Settings | None = None,
) -> AbstractAsyncContextManager[tuple[webtransport.TransportServer, int]]:
    return a_quic_server(webtransport.TransportServer, settings)


def a_call_server(
    settings: calls.Settings | None = None,
) -> AbstractAsyncContextManager[tuple[calls.CallServer, int]]:
    return a_quic_server(calls.CallServer, settings)


def a_quic_network(
    server: type[quic.Server], dialing: Callable[..., AbstractAsyncContextManager[quic.Connection]]
) -> Network:
    """Each dial is a QUIC connection on 127.0.0.1 to a server of that kind. A sever aborts the connection."""

    @asynccontextmanager
    async def make(serve: Serve) -> AsyncIterator[Dial]:
        async with a_quic_server(server) as (listening, port), anyio.create_task_group() as tasks:

            async def run(arrival: AbstractAsyncContextManager[quic.Connection]) -> None:
                async with arrival as connection:
                    await serve(connection, connection.abort)

            async def arrivals() -> None:
                while True:
                    tasks.start_soon(run, await listening.accept())

            tasks.start_soon(arrivals)

            @asynccontextmanager
            async def dial() -> AsyncIterator[Dialed]:
                async with dialing("127.0.0.1", port, quic_client()) as connection:
                    yield Dialed(connection, connection.abort)

            yield dial
            tasks.cancel_scope.cancel()

    return make


def a_free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@asynccontextmanager
async def _a_tunnel_over_http3(serve: Serve) -> AsyncIterator[Dial]:
    """Each dial is a tunnel call over HTTP/3 to nginx, which passes it to a `TunnelServer` over HTTP/2."""
    needs_nginx()
    with tempfile.TemporaryDirectory() as where:
        port = a_free_udp_port()
        async with (
            tunnel.TunnelServer.serving(await anyio.create_unix_listener(f"{where}/back")) as server,
            anyio.create_task_group() as tasks,
            an_nginx(where, quic_port=port),
        ):
            tasks.start_soon(_serve_arrivals, server, serve, tasks)

            @asynccontextmanager
            async def dial() -> AsyncIterator[Dialed]:
                async with calls.tunneling("127.0.0.1", port, quic_client(), authority="localhost") as mux:
                    yield Dialed(mux, mux._link.aclose)

            yield dial
            tasks.cancel_scope.cancel()


CARRIERS: dict[str, Network] = {
    **{f"mux-{link}": _a_mux_network(link) for link in LINKS},
    **{
        f"{kind}-{way}": a_message_network(kind, proxied=way == "nginx")
        for kind in get_args(MessageKind)
        for way in ("unix", "nginx")
    },
    **{
        f"edge-{down}-{way}": an_edge_network(down, proxied=way == "nginx")
        for down in get_args(MessageKind)
        for way in ("unix", "nginx")
    },
    "sockets-unix": _a_sockets_network,
    "ssh-asyncssh": _an_ssh_network(an_asyncssh_server),
    "ssh-openssh": _an_ssh_network(_an_openssh_server),
    "ssh-relay": _an_ssh_network(a_closed_openssh_server),
    "webtransport-udp": a_quic_network(webtransport.TransportServer, webtransport.dialing),
    "calls-udp": a_quic_network(calls.CallServer, calls.dialing),
    "tunnel-http3-nginx": _a_tunnel_over_http3,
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
