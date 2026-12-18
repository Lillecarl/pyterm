"""
Order holds within a lane and nowhere else: a key on the input lane
arrives while a file fills the bulk lane, and on one shared lane it
waits behind the file. A latest lane gives the newest message and skips
the stale ones. Lillecarl/pyterm#1105.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import anyio

from zmqlab.lanes import DELIVERY_OF, LANE_OF, Delivery, Kind, Lane
from zmqlab.link import End, Link, opened

#: A 10 MB file, in the chunks a sender would cut it into.
CHUNK = b"f" * 65_536
CHUNKS = 160
#: File chunks sent before the key. Fewer than the bulk lane holds, about
#: eight in each end's queue and a few in the kernel: the file's reader
#: waits for the key, so a file sender that filled the lane would never
#: let the key go.
AHEAD = 6


@contextlib.asynccontextmanager
async def a_link(context, tmp_path, lane_of=LANE_OF) -> AsyncIterator[tuple[Link, Link]]:
    "Both ends of a link: the binding end, then the dialling end."
    base = tmp_path / "link"
    async with opened(context, base, End.BINDS, lane_of) as binds, opened(context, base, End.DIALS, lane_of) as dials:
        yield binds, dials


async def file_then_key(sender: Link) -> None:
    "A file in flight, and a key typed once it is well under way, from tasks of their own."
    under_way = anyio.Event()

    async def sends_the_file() -> None:
        for number in range(CHUNKS):
            if number == AHEAD:
                under_way.set()
            await sender.send(Kind.FILE, CHUNK)

    async def types_a_key() -> None:
        await under_way.wait()
        await sender.send(Kind.KEY, b"q")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(sends_the_file)
        tasks.start_soon(types_a_key)


def test_a_latest_lane_carries_one_kind():
    "Conflate keeps one message per socket and takes one frame, so nothing else can name the kind."
    for lane, delivery in DELIVERY_OF.items():
        if delivery is Delivery.LATEST:
            assert [kind for kind, each in LANE_OF.items() if each is lane] == [Kind.TREE]


async def test_a_key_does_not_wait_behind_a_file(context, tmp_path):
    "The file's reader reads nothing until the key is in: on lanes of their own, neither holds the other."
    key_in = anyio.Event()
    read: list[Kind] = []

    async def reads_keys(receiver: Link) -> None:
        kind, payload = await receiver.receive(Lane.INPUT)
        assert (kind, payload) == (Kind.KEY, b"q")
        read.append(kind)
        key_in.set()

    async def reads_the_file(receiver: Link) -> None:
        await key_in.wait()
        for _ in range(CHUNKS):
            kind, _payload = await receiver.receive(Lane.BULK)
            read.append(kind)

    async with a_link(context, tmp_path) as (sender, receiver):
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(file_then_key, sender)
                tasks.start_soon(reads_keys, receiver)
                tasks.start_soon(reads_the_file, receiver)

    assert read[0] is Kind.KEY
    assert read.count(Kind.FILE) == CHUNKS


async def test_on_one_lane_the_key_waits_behind_the_file(context, tmp_path):
    "The control: one lane for both, and the key comes after every chunk sent before it."
    one_lane = dict.fromkeys(LANE_OF, Lane.BULK)
    read: list[Kind] = []

    async def reads(receiver: Link) -> None:
        while Kind.KEY not in read:
            kind, _payload = await receiver.receive(Lane.BULK)
            read.append(kind)
        for _ in range(CHUNKS - read.count(Kind.FILE)):
            await receiver.receive(Lane.BULK)

    async with a_link(context, tmp_path, one_lane) as (sender, receiver):
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(file_then_key, sender)
                tasks.start_soon(reads, receiver)

    assert read.index(Kind.KEY) >= AHEAD


async def test_a_latest_lane_skips_the_stale_and_ends_on_the_newest(context, tmp_path):
    """
    Conflate keeps the newest each queue holds *so far*: a receive while
    trees are still on their way gives an older one, and never one older
    than a tree already given. The last one sent always arrives.
    """
    count = 1000
    seen: list[int] = []
    async with a_link(context, tmp_path) as (sender, receiver):
        with anyio.fail_after(5):
            for number in range(count):
                await sender.send(Kind.TREE, b"%d" % number)
            while not seen or seen[-1] != count - 1:
                kind, payload = await receiver.receive(Lane.STATE)
                assert kind is Kind.TREE
                seen.append(int(payload))
    assert seen == sorted(set(seen)), "never an older tree after a newer one"
    assert len(seen) < count, "the stale ones were skipped"
