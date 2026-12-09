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

from zmqlab.lanes import Kind, Lane
from zmqlab.link import End, Link
from zmqlab.watch import LinkWatch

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


@contextlib.asynccontextmanager
async def watched(link: Link) -> AsyncIterator[LinkWatch]:
    watch = LinkWatch(link)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(watch.run)
        yield watch
        tasks.cancel_scope.cancel()


async def test_a_link_is_up_once_every_lane_shook_hands(context, tmp_path):
    binds = Link(context, tmp_path / "link", End.BINDS)
    async with watched(binds) as watch:
        assert not watch.up
        dials = Link(context, tmp_path / "link", End.DIALS)
        with anyio.fail_after(5):
            await watch.until(True)
        dials.close()
        with anyio.fail_after(5):
            await watch.until(False)


async def test_a_frozen_peer_is_found_down_by_heartbeats_and_comes_back(context, tmp_path):
    base = tmp_path / "far"
    async with a_far_end(base) as far:
        near = Link(context, base, End.DIALS, heartbeat=HEARTBEAT)
        async with watched(near) as watch:
            with anyio.fail_after(5):
                await watch.until(True)
            far.send_signal(signal.SIGSTOP)
            with anyio.fail_after(10 * HEARTBEAT):
                await watch.until(False)
            far.send_signal(signal.SIGCONT)
            with anyio.fail_after(5):
                await watch.until(True)
            assert (watch.ups, watch.downs) == (2, 1)


async def test_without_heartbeats_a_frozen_peer_looks_up(context, tmp_path):
    "The control: nothing closes, so nothing says the peer is gone."
    base = tmp_path / "far"
    async with a_far_end(base) as far:
        near = Link(context, base, End.DIALS)
        async with watched(near) as watch:
            with anyio.fail_after(5):
                await watch.until(True)
            far.send_signal(signal.SIGSTOP)
            with anyio.move_on_after(30 * HEARTBEAT):
                await watch.until(False)
            assert watch.up


async def test_an_ordered_lane_is_ordered_only_within_one_connection(context, tmp_path):
    """
    Keys sent before the freeze, during it, after the heartbeats dropped
    the peer, and after it came back. All of them come back, once each:
    the dialling end keeps its queue across a reconnect, and the frozen
    end still had what it was sent. A far end that restarts has neither.

    **But not in order.** Measured on both backends:
    `0..11, 20, 12, 21, 13, ... 27, 19, 28, 29, 30..39`. Keys 12 to 19 sat
    in the old connection when the frozen end woke, and 20 to 29 in the
    new one. The binding DEALER held both connections at once and took
    from them in turn. So a lane is ordered within one connection only,
    and pymux on ZeroMQ needs a sequence number on each ordered lane, or a
    binding end that knows its connections apart (a ROUTER) and drops the
    old one.
    """
    base = tmp_path / "far"
    echoed: list[int] = []
    arrived = anyio.Event()

    async with a_far_end(base) as far:
        near = Link(context, base, End.DIALS, heartbeat=HEARTBEAT)

        async def hears() -> None:
            nonlocal arrived
            while True:
                _kind, payload = await near.receive(Lane.INPUT)
                echoed.append(int(payload))
                arrived.set()
                arrived = anyio.Event()

        async def until_echoed(numbers: range) -> None:
            while not set(numbers) <= set(echoed):
                await arrived.wait()

        async def sends(numbers: range) -> None:
            for number in numbers:
                await near.send(Kind.KEY, b"%d" % number)

        async with watched(near) as watch, anyio.create_task_group() as tasks:
            tasks.start_soon(hears)
            with anyio.fail_after(5):
                await watch.until(True)
                await sends(range(10))
                await until_echoed(range(10))
            far.send_signal(signal.SIGSTOP)
            await sends(range(10, 20))
            with anyio.fail_after(10 * HEARTBEAT):
                await watch.until(False)
            await sends(range(20, 30))
            far.send_signal(signal.SIGCONT)
            with anyio.fail_after(5):
                await watch.until(True)
                await sends(range(30, 40))
                await until_echoed(range(30, 40))
            tasks.cancel_scope.cancel()

    assert sorted(echoed) == list(range(40)), "every key, once: %s" % (echoed,)
    old = [number for number in echoed if number < 20]
    new = [number for number in echoed if number >= 20]
    assert old == sorted(old) and new == sorted(new), "in order within each connection: %s" % (echoed,)
