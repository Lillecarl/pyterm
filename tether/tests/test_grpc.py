"""A mux lane is a gRPC call: grpcio, a real gRPC stack, talks to either end."""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import AsyncIterator

import anyio
import anyio.abc
import grpc
import grpc.aio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from conftest import a_free_udp_port, an_nginx, quic_client

from tether import calls
from tether.framing import read_message
from tether.mux import Mux, MuxArrivals, Side
from tether.wire import frame

NO_PROXY = [("grpc.enable_http_proxy", 0)]


async def echo(requests: AsyncIterator[bytes], context: grpc.aio.ServicerContext) -> AsyncIterator[bytes]:
    async for request in requests:
        yield request


async def test_a_grpc_client_calls_a_lane() -> None:
    labels: list[str] = []
    with anyio.fail_after(10):
        async with await anyio.create_tcp_listener(local_host="127.0.0.1") as listeners:
            [listener] = listeners.listeners
            port = listener.extra(anyio.abc.SocketAttribute.local_port)

            async def serve() -> None:
                async with await MuxArrivals(listener).accept() as mux:
                    lane = await mux.accept()
                    labels.append(lane.label)
                    with contextlib.suppress(anyio.EndOfStream):
                        while True:
                            await lane.send(await lane.receive())
                    await lane.send_eof()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(serve)
                async with grpc.aio.insecure_channel(f"127.0.0.1:{port}", options=NO_PROXY) as channel:
                    call = channel.stream_stream("/echo.Echo/Bidi")(iter([b"one", b"two"]))
                    assert [reply async for reply in call] == [b"one", b"two"]
                    assert await call.code() == grpc.StatusCode.OK
    assert labels == ["echo.Echo/Bidi"]


async def test_a_proxy_with_no_backend_breaks_the_lane() -> None:
    """nginx answers HTTP 502 with a page of its own, and none of the page reaches the lane."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with an_nginx(where) as front, Mux.over(await anyio.connect_unix(front), Side.DIALER) as mux:
            lane = await mux.open("x")
            await lane.send_eof()
            with pytest.raises(anyio.BrokenResourceError) as raised:
                await lane.receive()
            assert "HTTP status 502" in str(raised.value.__cause__)


async def test_a_proxy_with_no_backend_breaks_an_http3_lane() -> None:
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        port = a_free_udp_port()
        async with (
            an_nginx(where, quic_port=port),
            calls.dialing("127.0.0.1", port, quic_client(), calls.Settings(spares=0), "localhost") as dialer,
        ):
            lane = await dialer.open("x")
            await lane.send_eof()
            with pytest.raises(anyio.BrokenResourceError) as raised:
                await lane.receive()
            assert "HTTP status 502" in str(raised.value.__cause__)


async def test_a_lane_calls_a_grpc_server() -> None:
    """A gRPC server answers the dialer's spares with UNIMPLEMENTED, which stops them and breaks nothing else."""
    server = grpc.aio.server(options=NO_PROXY)
    methods = {"Bidi": grpc.stream_stream_rpc_method_handler(echo)}
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("echo.Echo", methods),))
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        with anyio.fail_after(10):
            async with Mux.over(await anyio.connect_tcp("127.0.0.1", port), Side.DIALER) as mux:
                await calls_echo(mux)
    finally:
        await server.stop(None)


async def test_an_http3_lane_calls_a_grpc_server_through_nginx() -> None:
    """nginx takes the call over HTTP/3 and passes it over HTTP/2 to grpcio, which answers the spares too."""
    server = grpc.aio.server(options=NO_PROXY)
    methods = {"Bidi": grpc.stream_stream_rpc_method_handler(echo)}
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("echo.Echo", methods),))
    with tempfile.TemporaryDirectory() as where:
        server.add_insecure_port(f"unix:{where}/back")
        await server.start()
        try:
            port = a_free_udp_port()
            with anyio.fail_after(10):
                async with (
                    an_nginx(where, quic_port=port),
                    calls.dialing("127.0.0.1", port, quic_client(), authority="localhost") as dialer,
                ):
                    await calls_echo(dialer)
                    assert not dialer._parking, "grpcio answered a spare without a label"
        finally:
            await server.stop(None)


async def calls_echo(carrier: Mux | calls.Calls) -> None:
    """Call the echo server's method twice, and a method it lacks."""
    lane = await carrier.open("echo.Echo/Bidi")
    await lane.send(frame(b"one") + frame(b"two"))
    await lane.send_eof()
    reader = BufferedByteReceiveStream(lane)
    assert [await read_message(reader, 64) for _ in range(2)] == [b"one", b"two"]
    with pytest.raises(anyio.EndOfStream):
        await read_message(reader, 64)

    missing = await carrier.open("echo.Echo/Missing")
    await missing.send_eof()
    with pytest.raises(anyio.BrokenResourceError) as raised:
        await missing.receive()
    assert "grpc-status 12" in str(raised.value.__cause__)
