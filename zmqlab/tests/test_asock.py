"""
anyio drives a ZeroMQ socket on asyncio and on trio, with a sender and a
receiver on one socket at once: the descriptor is edge-triggered and
anyio allows one waiter on it (`zmqlab.asock`).
"""

from __future__ import annotations

import anyio
import zmq

from zmqlab.asock import AnyioSocket

COUNT = 2000


def pair(context, tmp_path, high_water: int = 1000) -> tuple[AnyioSocket, AnyioSocket]:
    "A ROUTER bound and a DEALER connected to it, over a Unix socket."
    address = "ipc://%s" % (tmp_path / "pair.sock",)
    router = context.socket(zmq.ROUTER)
    dealer = context.socket(zmq.DEALER)
    for socket in (router, dealer):
        socket.setsockopt(zmq.SNDHWM, high_water)
        socket.setsockopt(zmq.RCVHWM, high_water)
    dealer.setsockopt(zmq.IDENTITY, b"peer")
    router.bind(address)
    dealer.connect(address)
    return AnyioSocket(router), AnyioSocket(dealer)


async def test_both_ends_send_and_receive_at_once(context, tmp_path):
    "Each end sends while it receives, on one socket: neither wait loses the other's edge."
    router, dealer = pair(context, tmp_path)
    got: dict[str, list[int]] = {"router": [], "dealer": []}
    # The ROUTER needs the peer's identity, which arrives with its first message.
    introduced = anyio.Event()

    async def dealer_sends() -> None:
        for number in range(COUNT):
            await dealer.send([b"%d" % number])

    async def router_sends() -> None:
        await introduced.wait()
        for number in range(COUNT):
            await router.send([b"peer", b"%d" % number])

    async def router_receives() -> None:
        for _ in range(COUNT):
            _identity, body = await router.receive()
            got["router"].append(int(body))
            introduced.set()

    async def dealer_receives() -> None:
        for _ in range(COUNT):
            (body,) = await dealer.receive()
            got["dealer"].append(int(body))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            for job in (dealer_sends, router_sends, router_receives, dealer_receives):
                tasks.start_soon(job)

    assert got["router"] == list(range(COUNT))
    assert got["dealer"] == list(range(COUNT))


async def test_a_send_waits_at_the_high_water_mark_and_goes_on(context, tmp_path):
    "A sender held by a full queue goes on when the receiver drains it."
    router, dealer = pair(context, tmp_path, high_water=4)
    payload = b"x" * 100_000
    sent = anyio.Event()

    async def sends() -> None:
        for _ in range(50):
            await dealer.send([payload])
        sent.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(sends)
            await anyio.sleep(0.2)
            assert not sent.is_set(), "fifty large messages fit no queue of four"
            for _ in range(50):
                await router.receive()
    assert sent.is_set()
