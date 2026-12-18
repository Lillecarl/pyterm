"""
A link knows when it is down. A peer that closes its sockets is seen at
once; a frozen one, which closes nothing, only by heartbeats. The far
end runs in a process of its own so a test can stop it (`zmqlab.far`).
"""

from __future__ import annotations

import contextlib
import signal
import sys
from collections.abc import AsyncIterator

import anyio
import anyio.abc
import pytest

from zmqlab.lanes import Kind, Lane
from zmqlab.link import End, opened

#: Seconds between heartbeats: a frozen peer is dropped after three.
HEARTBEAT = 0.1


@contextlib.asynccontextmanager
async def a_far_end(base, heartbeat: float = HEARTBEAT) -> AsyncIterator[anyio.abc.Process]:
    "The far end, bound at `base`, once it says it is ready."
    process = await anyio.open_process([sys.executable, "-m", "zmqlab.far", str(base), str(heartbeat)])
    try:
        assert process.stdout is not None
        with anyio.fail_after(10):
            assert (await process.stdout.receive()).startswith(b"ready")
        yield process
    finally:
        if process.returncode is None:
            process.send_signal(signal.SIGCONT)
            process.kill()
        with anyio.CancelScope(shield=True):
            await process.wait()


async def test_a_link_is_up_once_every_lane_shook_hands(context, tmp_path):
    async with opened(context, tmp_path / "link", End.BINDS) as binds:
        assert not binds.watch.up
        async with opened(context, tmp_path / "link", End.DIALS):
            with anyio.fail_after(5):
                await binds.watch.until(True)
        with anyio.fail_after(5):
            await binds.watch.until(False)


async def test_a_frozen_peer_is_found_down_by_heartbeats_and_comes_back(context, tmp_path):
    base = tmp_path / "far"
    async with a_far_end(base) as far, opened(context, base, End.DIALS, heartbeat=HEARTBEAT) as near:
        with anyio.fail_after(5):
            await near.watch.until(True)
        far.send_signal(signal.SIGSTOP)
        with anyio.fail_after(10 * HEARTBEAT):
            await near.watch.until(False)
        far.send_signal(signal.SIGCONT)
        with anyio.fail_after(5):
            await near.watch.until(True)
        assert (near.watch.ups, near.watch.downs) == (2, 1)


async def test_without_heartbeats_a_frozen_peer_looks_up(context, tmp_path):
    "The control: nothing closes, so nothing says the peer is gone."
    base = tmp_path / "far"
    async with a_far_end(base) as far, opened(context, base, End.DIALS) as near:
        with anyio.fail_after(5):
            await near.watch.until(True)
        far.send_signal(signal.SIGSTOP)
        with anyio.move_on_after(30 * HEARTBEAT):
            await near.watch.until(False)
        assert near.watch.up


@pytest.mark.parametrize("n", [10, 300])
async def test_an_ordered_lane_delivers_every_key_once_in_order_across_a_reconnect(context, tmp_path, n):
    """
    `n` keys before the freeze, `n` during it, `n` after the heartbeats
    dropped the peer and `n` after it came back, each echoed by the far end.

    ZeroMQ alone both reorders and loses here (`zmqlab.reliable`): the
    echoes the far end sent first after it woke went into the connection
    the near end had already closed, in 2 runs of 10.
    """
    base = tmp_path / "far"
    echoed: list[int] = []
    arrived = anyio.Event()

    async with (
        a_far_end(base) as far,
        opened(context, base, End.DIALS, heartbeat=HEARTBEAT, resend_after=3 * HEARTBEAT) as near,
    ):

        async def hears() -> None:
            nonlocal arrived
            while True:
                _kind, payload = await near.receive(Lane.INPUT)
                echoed.append(int(payload))
                arrived.set()
                arrived = anyio.Event()

        async def until_echoed(count: int) -> None:
            while len(echoed) < count:
                await arrived.wait()

        async def sends(numbers: range) -> None:
            for number in numbers:
                await near.send(Kind.KEY, b"%d" % number)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(hears)
            with anyio.fail_after(5):
                await near.watch.until(True)
                await sends(range(n))
                await until_echoed(n)
            far.send_signal(signal.SIGSTOP)
            await sends(range(n, 2 * n))
            with anyio.fail_after(10 * HEARTBEAT):
                await near.watch.until(False)
            await sends(range(2 * n, 3 * n))
            far.send_signal(signal.SIGCONT)
            with anyio.fail_after(5):
                await near.watch.until(True)
                await sends(range(3 * n, 4 * n))
            with anyio.move_on_after(5):
                await until_echoed(4 * n)
            tasks.cancel_scope.cancel()

        in_order = near.in_order[Lane.INPUT]
        assert echoed == list(range(4 * n)), "every key once, in order: got %d, near expects %d, holds %s" % (
            len(echoed),
            in_order.expected,
            sorted(in_order.held)[:20],
        )
