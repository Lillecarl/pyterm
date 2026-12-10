"""What the WebTransport carrier adds to the contract: keepalive, refusals, and a dial that reaches nothing."""

from __future__ import annotations

import contextlib
import dataclasses
import socket
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import msgspec
import pytest
from aioquic.buffer import Buffer
from aioquic.quic.connection import NetworkAddress, QuicConnection
from aioquic.quic.packet import QuicPacketType, QuicProtocolVersion, pull_quic_header
from conftest import a_webtransport_server, quic_client

from pywire import quic, webtransport
from pywire.framing import frame
from pywire.mux import Headers
from pywire.quic import QuicLane
from pywire.webtransport import Greeting, Settings, Transport


@asynccontextmanager
async def a_session(
    settings: Settings | None = None, idle_timeout: float = 60.0
) -> AsyncIterator[tuple[Transport, Transport]]:
    """One dialed session and the server's side of it."""
    client = dataclasses.replace(quic_client(), idle_timeout=idle_timeout)
    async with a_webtransport_server(settings) as (server, port):
        server._configuration = dataclasses.replace(server._configuration, idle_timeout=idle_timeout)
        async with webtransport.dialing("127.0.0.1", port, client, settings) as dialer:
            async with await server.accept() as listener:
                yield dialer, listener


def a_raw_stream(transport: Transport, first: bytes, *, unidirectional: bool = False) -> QuicLane:
    """A stream that starts with *first*, not with a greeting of this side's, watched as a lane."""
    assert transport._session is not None
    ident = transport._h3.create_webtransport_stream(transport._session, is_unidirectional=unidirectional)
    transport._quic.send_stream_data(ident, first)
    lane = transport._lanes[ident] = QuicLane(transport, ident, "raw")
    transport._wake()
    return lane


class Silent(Transport):
    """A dialer that completes QUIC's handshake and never asks for a session."""

    async def _start(self, authority: str, headers: Headers) -> None:
        await self._opened.wait()
        self._check()


async def still_works(dialer: Transport, listener: Transport) -> None:
    near = await dialer.open("fine")
    await near.send(b"y")
    far = await listener.accept()
    assert (far.label, await far.receive()) == ("fine", b"y")
    await far.send(b"z")
    assert await near.receive() == b"z"


async def test_a_quiet_session_outlives_the_idle_timeout() -> None:
    with anyio.fail_after(5):
        async with a_session(Settings(keepalive=0.1), idle_timeout=0.5) as (dialer, listener):
            near = await dialer.open("quiet")
            await near.send(b"x")
            far = await listener.accept()
            assert await far.receive() == b"x"
            await anyio.sleep(1.5)
            await far.send(b"still here")
            assert await near.receive() == b"still here"


async def test_without_keepalive_the_idle_timeout_ends_the_lanes() -> None:
    with anyio.fail_after(5):
        async with a_session(Settings(keepalive=60), idle_timeout=0.5) as (dialer, listener):
            near = await dialer.open("quiet")
            await near.send(b"x")
            far = await listener.accept()
            assert await far.receive() == b"x"
            with pytest.raises(anyio.BrokenResourceError):
                await near.receive()


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(struct.pack(">BI", 1, 1) + b"x", id="compressed"),
        pytest.param(struct.pack(">BI", 0, 5000), id="over-the-limit"),
        pytest.param(struct.pack(">BI", 0, 3) + b"\xc1\xc1\xc1", id="not-msgpack"),
    ],
)
async def test_a_bad_greeting_is_refused(first: bytes) -> None:
    with anyio.fail_after(5):
        async with a_session() as (dialer, listener):
            raw = a_raw_stream(dialer, first)
            with pytest.raises(anyio.BrokenResourceError):
                await raw.receive()
            assert listener.refused == 1
            await still_works(dialer, listener)


@pytest.mark.parametrize(
    "first",
    [pytest.param(b"", id="nothing"), pytest.param(struct.pack(">BI", 0, 9) + b"part", id="part")],
)
async def test_a_greeting_that_never_finishes_is_refused(first: bytes) -> None:
    """A silent stream holds one of QUIC's stream slots, so it gets a deadline."""
    with anyio.fail_after(5):
        async with a_session(Settings(greeting_timeout=0.2)) as (dialer, listener):
            raw = a_raw_stream(dialer, first)
            with pytest.raises(anyio.BrokenResourceError):
                await raw.receive()
            assert listener.refused == 1
            assert not listener._greetings
            await still_works(dialer, listener)


async def test_a_stream_with_half_a_header_is_refused() -> None:
    """HTTP/3 reports nothing of it, but it holds a stream slot all the same."""
    with anyio.fail_after(5):
        async with a_session(Settings(greeting_timeout=0.2)) as (dialer, listener):
            ident = dialer._quic.get_next_available_stream_id()
            # The first byte of the two that encode WebTransport's stream type, 0x41.
            dialer._quic.send_stream_data(ident, b"\x40")
            raw = dialer._lanes[ident] = QuicLane(dialer, ident, "raw")
            dialer._wake()
            with pytest.raises(anyio.BrokenResourceError):
                await raw.receive()
            assert listener.refused == 1
            assert not listener._greetings
            await still_works(dialer, listener)


async def test_a_unidirectional_stream_is_refused() -> None:
    """A lane goes both ways, so a greeting on a one-way stream opens none."""
    with anyio.fail_after(5):
        async with a_session() as (dialer, listener):
            raw = a_raw_stream(dialer, frame(msgspec.msgpack.encode(Greeting("one-way"))), unidirectional=True)
            while raw._stopped is None:
                await raw._changed.wait()
            assert listener.refused == 1
            await still_works(dialer, listener)


async def test_trailers_on_the_session_change_nothing() -> None:
    with anyio.fail_after(5):
        async with a_session() as (dialer, listener):
            assert dialer._session is not None
            dialer._h3.send_headers(dialer._session, [(b"x-pywire", b"trailer")])
            dialer._wake()
            await still_works(dialer, listener)


async def test_lanes_come_and_go_past_the_stream_limit() -> None:
    """More lanes than QUIC's first stream limit, each ended by a goodbye or by an early close."""
    with anyio.fail_after(10):
        async with a_session() as (dialer, listener):
            for index in range(300):
                near = await dialer.open("lane-%d" % (index,))
                await near.send(b"x")
                far = await listener.accept()
                assert await far.receive() == b"x"
                if index % 2:
                    await near.send_eof()
                    await far.send_eof()
                    with pytest.raises(anyio.EndOfStream):
                        await far.receive()
                    with pytest.raises(anyio.EndOfStream):
                        await near.receive()
                else:
                    await near.aclose()
                    with pytest.raises((anyio.BrokenResourceError, anyio.EndOfStream)):
                        await far.receive()
                await near.aclose()
                await far.aclose()
            assert (dialer._lanes, listener._lanes) == ({}, {})
            await still_works(dialer, listener)
            assert len(dialer._quic._streams) < 20, "QUIC keeps the state of closed lanes"


async def test_two_sessions_share_a_server() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server() as (server, port):
            async with (
                webtransport.dialing("127.0.0.1", port, quic_client()) as one,
                webtransport.dialing("127.0.0.1", port, quic_client()) as two,
                await server.accept() as first,
                await server.accept() as second,
            ):
                for dialer in (one, two):
                    lane = await dialer.open("which")
                    await lane.send(b"%d" % (id(dialer),))
                    await lane.send_eof()
                labels = {(await (await far.accept()).receive()) for far in (first, second)}
                assert labels == {b"%d" % (id(one),), b"%d" % (id(two),)}


async def test_a_connection_that_fails_leaves_the_others_alone() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server() as (server, port):
            async with (
                webtransport.dialing("127.0.0.1", port, quic_client()) as doomed,
                await server.accept() as doomed_far,
            ):
                near = await doomed.open("doomed")

                def broken(event: object) -> list[object]:
                    raise RuntimeError("a fault the carrier did not expect")

                doomed_far._h3.handle_event = broken  # type: ignore[method-assign]
                await near.send(b"x")
                with pytest.raises(anyio.BrokenResourceError):
                    await near.receive()
                assert isinstance(doomed_far.failure, anyio.BrokenResourceError)
                assert isinstance(doomed_far.failure.__cause__, RuntimeError)
                async with (
                    webtransport.dialing("127.0.0.1", port, quic_client()) as dialer,
                    await server.accept() as listener,
                ):
                    await still_works(dialer, listener)


async def test_a_full_server_answers_503() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server(Settings(pending_opens=0)) as (server, port):
            with pytest.raises(anyio.BrokenResourceError, match="HTTP status 503"):
                async with webtransport.dialing("127.0.0.1", port, quic_client()):
                    pass
            assert server.refused == 1


async def test_a_server_at_its_connection_limit_drops_new_ones() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server(Settings(connections=1)) as (server, port):
            async with webtransport.dialing("127.0.0.1", port, quic_client()) as one, await server.accept():
                with pytest.raises(TimeoutError):
                    async with webtransport.dialing("127.0.0.1", port, quic_client(), Settings(handshake_timeout=0.5)):
                        pass
                assert server.dropped >= 1
                assert one.failure is None
            async with (
                webtransport.dialing("127.0.0.1", port, quic_client()) as dialer,
                await server.accept() as listener,
            ):
                await still_works(dialer, listener)
            assert len(server._connections) <= 1


async def test_a_server_closes_a_connection_that_never_opens_a_carrier() -> None:
    """A half-open connection would hold one of the server's places until QUIC's idle timeout."""
    with anyio.fail_after(5):
        async with a_webtransport_server(Settings(connections=1, handshake_timeout=0.3)) as (server, port):
            with pytest.raises(anyio.BrokenResourceError):
                async with quic.dialing(Silent, "127.0.0.1", port, quic_client()):
                    pass
            async with (
                webtransport.dialing("127.0.0.1", port, quic_client()) as dialer,
                await server.accept() as listener,
            ):
                await still_works(dialer, listener)


async def test_a_clean_close_delivers_a_tail_that_was_lost() -> None:
    """CONNECTION_CLOSE ends retransmission, so the close waits for the peer's acknowledgements."""
    got = bytearray()
    with anyio.fail_after(5):
        async with a_webtransport_server() as (server, port), anyio.create_task_group() as tasks:

            async def listen() -> None:
                async with await server.accept() as listener:
                    far = await listener.accept()
                    with contextlib.suppress(anyio.EndOfStream):
                        while True:
                            got.extend(await far.receive())

            tasks.start_soon(listen)
            async with webtransport.dialing("127.0.0.1", port, quic_client()) as dialer:
                sent = dialer._send
                dropping = False

                async def lossy(data: bytes, addr: NetworkAddress) -> None:
                    if not dropping:
                        await sent(data, addr)

                dialer._send = lossy
                near = await dialer.open("tail")
                await near.send(b"head")
                await dialer._drain()
                dropping = True
                await near.send(b"tail")
                await near.send_eof()
                await dialer._drain()
                assert dialer._unacknowledged()
                dropping = False
    assert got == b"headtail"


def an_initial() -> bytes:
    """A client's first datagram, as a peer with a spoofed address would send it."""
    client = QuicConnection(configuration=Transport.configured(quic_client(), Settings(), is_client=True))
    client.connect(("127.0.0.1", 9), now=0.0)
    # The ClientHello may take two datagrams; the first starts the connection.
    return client.datagrams_to_send(now=0.0)[0][0]


async def test_a_first_datagram_gets_a_retry_and_no_connection() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server() as (server, _):
            reply = server._datagram(an_initial(), ("127.0.0.1", 9))
            assert reply is not None
            assert pull_quic_header(Buffer(data=reply), host_cid_length=8).packet_type == QuicPacketType.RETRY
            assert not server._connections


async def test_without_retry_a_first_datagram_opens_a_connection() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server(Settings(retry=False)) as (server, port):
            assert server._datagram(an_initial(), ("127.0.0.1", 9)) is None
            assert len(server._connections) == 1
            async with (
                webtransport.dialing("127.0.0.1", port, quic_client()) as dialer,
                await server.accept() as listener,
            ):
                await still_works(dialer, listener)


async def test_a_client_of_another_version_fails_at_once() -> None:
    """The server names its versions, so the dial ends without waiting out the handshake timeout."""
    with anyio.fail_after(2):
        async with a_webtransport_server() as (server, port):
            server._configuration = dataclasses.replace(
                server._configuration, supported_versions=[QuicProtocolVersion.VERSION_1]
            )
            client = dataclasses.replace(quic_client(), supported_versions=[QuicProtocolVersion.VERSION_2])
            with pytest.raises(anyio.BrokenResourceError):
                async with webtransport.dialing("127.0.0.1", port, client, Settings(handshake_timeout=10)):
                    pass
            assert not server._connections


async def test_a_dial_to_nothing_fails() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    with anyio.fail_after(5):
        with pytest.raises((anyio.BrokenResourceError, OSError)):
            async with webtransport.dialing("127.0.0.1", port, quic_client(), Settings(handshake_timeout=2)):
                pass


async def test_a_client_that_trusts_another_certificate_is_refused() -> None:
    with anyio.fail_after(5):
        async with a_webtransport_server() as (_, port):
            stranger = dataclasses.replace(quic_client(), cadata=None, cafile=None)
            with pytest.raises(anyio.BrokenResourceError):
                async with webtransport.dialing("127.0.0.1", port, stranger):
                    pass
