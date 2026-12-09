"""
A link's lanes over one SSH connection, each lane its own channel
(`zmqlab.backhaul`). Each test runs against asyncssh's server in this
process and against a real sshd (`ssh_servers`); the far end is a
process of its own (`zmqlab.far`).
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import anyio
import asyncssh
from test_watch import HEARTBEAT, a_far_end, watched

from zmqlab.backhaul import Backhaul
from zmqlab.lanes import Kind, Lane
from zmqlab.link import End, Link

#: A 10 MB file, in the chunks a sender would cut it into.
CHUNK = b"f" * 65_536
CHUNKS = 160
#: Chunks sent before the key: past ZeroMQ's queues of eight, into the
#: channel, and short of what the channel and the far end together hold.
AHEAD = 20


@contextlib.asynccontextmanager
async def over_ssh(context, tmp_path, connect) -> AsyncIterator[tuple[Link, Backhaul, asyncssh.SSHClientConnection]]:
    "The near end of a link whose far end is reached over SSH, once the link is up."
    there = tmp_path / "there" / "far"
    here = tmp_path / "here" / "near"
    there.parent.mkdir()
    here.parent.mkdir()
    async with a_far_end(there), connect() as ssh, anyio.create_task_group() as tasks:
        backhaul = Backhaul(ssh, here, there)
        await tasks.start(backhaul.run)
        near = Link(context, here, End.DIALS, heartbeat=HEARTBEAT)
        try:
            yield near, backhaul, ssh
        finally:
            near.close()
            tasks.cancel_scope.cancel()


async def test_a_key_goes_over_ssh_and_back(context, tmp_path, ssh_connect):
    async with over_ssh(context, tmp_path, ssh_connect) as (near, backhaul, _ssh), watched(near) as watch:
        with anyio.fail_after(5):
            await watch.until(True)
            await near.send(Kind.KEY, b"q")
            assert await near.receive(Lane.INPUT) == (Kind.KEY, b"q")
    assert backhaul.carried[Lane.INPUT].back > 0


async def test_a_key_goes_around_a_file_the_far_end_never_reads(context, tmp_path, ssh_connect):
    """
    The far end reads no file, so the file fills its lane, then that
    lane's SSH channel window, and its sender waits. The key's channel
    has a window of its own on the same TCP connection: it goes, and
    its echo comes back, while the file still waits.
    """
    async with over_ssh(context, tmp_path, ssh_connect) as (near, _backhaul, _ssh), watched(near) as watch:
        with anyio.fail_after(5):
            await watch.until(True)
        file_sent = anyio.Event()
        under_way = anyio.Event()

        async def sends_the_file() -> None:
            for number in range(CHUNKS):
                if number == AHEAD:
                    under_way.set()
                await near.send(Kind.FILE, CHUNK)
            file_sent.set()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(sends_the_file)
            with anyio.fail_after(5):
                await under_way.wait()
                await near.send(Kind.KEY, b"q")
                assert await near.receive(Lane.INPUT) == (Kind.KEY, b"q")
            assert not file_sent.is_set(), "the far end reads no file, so all of it never fits"
            tasks.cancel_scope.cancel()


async def test_the_link_is_down_once_the_ssh_connection_is(context, tmp_path, ssh_connect):
    async with over_ssh(context, tmp_path, ssh_connect) as (near, _backhaul, ssh), watched(near) as watch:
        with anyio.fail_after(5):
            await watch.until(True)
        ssh.close()
        with anyio.fail_after(10 * HEARTBEAT):
            await watch.until(False)
