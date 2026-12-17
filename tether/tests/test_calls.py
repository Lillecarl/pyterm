"""What gRPC calls over HTTP/3 add to the contract: spares, statuses, header credit, and refusals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
from aioquic.quic.configuration import QuicConfiguration
from conftest import a_call_server, quic_client

from tether import calls
from tether.calls import Calls, Settings


@asynccontextmanager
async def a_connection(settings: Settings | None = None) -> AsyncIterator[tuple[Calls, Calls]]:
    """One dialed connection and the server's side of it."""
    async with a_call_server(settings) as (server, port):
        async with calls.dialing("127.0.0.1", port, quic_client(), settings) as dialer:
            async with await server.accept() as listener:
                yield dialer, listener


async def still_works(dialer: Calls, listener: Calls) -> None:
    for near_side, far_side in ((dialer, listener), (listener, dialer)):
        near = await near_side.open("fine")
        await near.send(b"y")
        far = await far_side.accept()
        assert (far.label, await far.receive()) == ("fine", b"y")
        await far.send(b"z")
        assert await near.receive() == b"z"
        await near.aclose()
        await far.aclose()


async def test_header_credit_comes_back_on_every_stream() -> None:
    """Each lane costs header bytes on its stream and on the QPACK streams. A small window holds few of them."""
    with anyio.fail_after(20):
        async with a_connection(Settings(window=2048)) as (dialer, listener):
            for number in range(300):
                for near_side, far_side in ((dialer, listener), (listener, dialer)):
                    label = f"lane-{number}-{'x' * (number % 50)}"
                    near = await near_side.open(label)
                    await near.send(b"hi")
                    await near.send_eof()
                    far = await far_side.accept()
                    assert (far.label, await far.receive()) == (label, b"hi")
                    await far.send_eof()
                    await near.aclose()
                    await far.aclose()
            await still_works(dialer, listener)
            assert (dialer._lanes, listener._lanes) == ({}, {})
            for side in (dialer, listener):
                assert len(side._quic._streams) < 20, "QUIC keeps the state of closed lanes"
                assert len(side._h3._stream) < 20, "HTTP/3 keeps the state of closed calls"
                assert len(side._written) < 20


async def test_more_lanes_than_the_peer_allows_at_once_wait_their_turn() -> None:
    """QUIC lets a peer hold 128 streams. Lanes past that open as earlier ones end."""
    labels: list[str] = []

    async def answer(listener: Calls) -> None:
        for _ in range(200):
            far = await listener.accept()
            assert await far.receive() == b"m"
            labels.append(far.label)
            await far.send_eof()
            await far.aclose()

    with anyio.fail_after(20):
        # A queue past QUIC's limit: what holds the lanes back is the limit, not a refusal.
        async with a_connection(Settings(pending_opens=256)) as (dialer, listener), anyio.create_task_group() as tasks:
            tasks.start_soon(answer, listener)
            nears = [await dialer.open(f"many-{number}") for number in range(200)]
            for near in nears:
                await near.send(b"m")
                await near.send_eof()
            for near in nears:
                with pytest.raises(anyio.EndOfStream):
                    await near.receive()
                await near.aclose()
    assert sorted(labels) == sorted(near.label for near in nears)


async def test_the_listener_opens_lanes_past_its_spares() -> None:
    with anyio.fail_after(10):
        async with a_connection(Settings(spares=2)) as (dialer, listener):
            fars = [await listener.open(f"from-listener-{number}") for number in range(10)]
            for far in fars:
                await far.send(b"l")
            nears = {near.label: near for near in [await dialer.accept() for _ in fars]}
            assert sorted(nears) == sorted(far.label for far in fars)
            assert {await near.receive() for near in nears.values()} == {b"l"}


async def test_a_failed_grpc_status_breaks_the_lane_after_its_data() -> None:
    with anyio.fail_after(5):
        async with a_connection() as (dialer, listener):
            near = await dialer.open("doomed")
            await near.send(b"x")
            far = await listener.accept()
            assert await far.receive() == b"x"
            await far.send(b"last words")
            await listener._drain()
            listener._h3.send_headers(
                far.ident, [(b"grpc-status", b"13"), (b"grpc-message", b"it%20broke")], end_stream=True
            )
            listener._wake()
            assert await near.receive() == b"last words"
            with pytest.raises(anyio.BrokenResourceError) as caught:
                await near.receive()
            assert "grpc-status 13: it broke" in str(caught.value.__cause__)
            await still_works(dialer, listener)


async def test_a_spare_answered_without_a_label_ends_the_spares() -> None:
    """A plain gRPC server answers a spare as any call, so the dialer stops offering them."""
    with anyio.fail_after(5):
        async with a_connection() as (dialer, listener):
            while not listener._spares:
                await listener._spare.wait()
            spare = listener._spares.popleft()
            listener._h3.send_headers(spare, [(b":status", b"200"), (b"content-type", b"application/grpc")])
            listener._wake()
            # The answer leaves before the lanes `still_works` opens, and loopback loses nothing.
            await still_works(dialer, listener)
            assert not dialer._parking
            assert spare not in dialer._parked


async def test_a_call_that_is_not_a_lane_gets_its_credit_back() -> None:
    """A call the listener refused still delivers body bytes for a while: nothing may hold their credit."""
    with anyio.fail_after(10):
        async with a_connection(Settings(window=4096, pending_opens=1)) as (dialer, listener):
            first = await dialer.open("held")
            await first.send(b"h")
            refused = await dialer.open("refused")
            await refused.send(b"r" * 3000)
            with pytest.raises(anyio.BrokenResourceError):
                await refused.receive()
            assert listener.refused == 1
            assert (await listener.accept()).label == "held"
            await still_works(dialer, listener)


async def test_a_goaway_ends_the_carrier() -> None:
    """A balancer sends GOAWAY when it reloads. The carrier ends, and the session above redials."""
    with anyio.fail_after(5):
        async with a_connection() as (dialer, listener):
            listener._h3.send_goaway()
            listener._wake()
            with pytest.raises(anyio.BrokenResourceError, match="going away"):
                await dialer.accept()
            with pytest.raises(anyio.BrokenResourceError):
                await dialer.open("late")


async def test_a_listener_with_no_spare_gives_up_in_time() -> None:
    """A proxy can stop the spares for good, and nothing else tells the listener."""
    with anyio.fail_after(5):
        async with a_connection(Settings(spares=0, spare_timeout=0.2)) as (dialer, listener):
            with pytest.raises(anyio.BrokenResourceError, match="no spare call"):
                await listener.open("never")
            assert listener.failure is None
            near = await dialer.open("fine")
            await near.send(b"y")
            far = await listener.accept()
            assert (far.label, await far.receive()) == ("fine", b"y")


async def test_a_listener_waiting_for_a_spare_learns_of_the_end() -> None:
    with anyio.fail_after(5):
        async with a_connection(Settings(spares=0)) as (_, listener), anyio.create_task_group() as tasks:

            async def waits() -> None:
                with pytest.raises(anyio.BrokenResourceError):
                    await listener.open("never")

            tasks.start_soon(waits)
            await anyio.wait_all_tasks_blocked()
            await listener.abort()


async def test_a_full_server_closes_the_connection() -> None:
    with anyio.fail_after(5):
        async with a_call_server(Settings(pending_opens=1)) as (server, port):
            async with (
                calls.dialing("127.0.0.1", port, quic_client()),
                calls.dialing("127.0.0.1", port, quic_client()) as second,
            ):
                with pytest.raises(anyio.BrokenResourceError, match="no room"):
                    await second.accept()
            assert server.refused == 1


async def test_a_dial_to_nothing_fails() -> None:
    with anyio.fail_after(5), pytest.raises(TimeoutError):
        async with calls.dialing("127.0.0.1", 9, quic_client(), Settings(handshake_timeout=1)):
            pass


async def test_an_untrusted_certificate_is_refused() -> None:
    stranger = QuicConfiguration(server_name="localhost")
    with anyio.fail_after(5):
        async with a_call_server() as (_, port):
            with pytest.raises(anyio.BrokenResourceError):
                async with calls.dialing("127.0.0.1", port, stranger):
                    pass
