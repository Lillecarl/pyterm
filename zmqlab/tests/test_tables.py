"""
SQL over live links (`zmqlab.tables`): the same query asked twice sees
what changed between, with nothing copied into SQLite.
"""

from __future__ import annotations

import anyio
import apsw
from test_backhaul import over_ssh

from zmqlab.lanes import Kind, Lane
from zmqlab.link import End, opened
from zmqlab.tables import Station, register


def a_database(station: Station) -> apsw.Connection:
    db = apsw.Connection(":memory:")
    register(db, station)
    return db


async def test_a_query_sees_the_link_as_it_is_now(context, tmp_path):
    base = tmp_path / "link"
    async with opened(context, base, End.BINDS) as binds, opened(context, base, End.DIALS) as dials:
        db = a_database(Station(links={"near": dials, "far": binds}))
        counts = "SELECT link, sent, received FROM lanes WHERE lane = ? ORDER BY link"
        assert db.execute(counts, (Lane.INPUT,)).fetchall() == [("far", 0, 0), ("near", 0, 0)]

        with anyio.fail_after(5):
            await binds.watch.until(True)
            for key in b"abc":
                await dials.send(Kind.KEY, bytes([key]))
            for _ in range(3):
                await binds.receive(Lane.INPUT)

        assert db.execute(counts, (Lane.INPUT,)).fetchall() == [("far", 0, 3), ("near", 3, 0)]
        assert db.execute("SELECT up, ups FROM links WHERE link = 'far'").fetchall() == [(1, 1)]
        far_input = "SELECT received, held, ready FROM lanes WHERE link = 'far' AND lane = 'input'"
        assert db.execute(far_input).fetchall() == [(3, 0, 0)]
        latest = db.execute("SELECT held, unacked FROM lanes WHERE delivery = 'latest'").fetchall()
        assert latest == [(None, None), (None, None)], "a latest lane numbers nothing, so it keeps nothing"


async def test_a_query_sees_what_each_lane_carried_over_ssh(context, tmp_path, ssh_connect):
    async with over_ssh(context, tmp_path, ssh_connect) as (near, backhaul, _ssh):
        db = a_database(Station(links={"there": near}, backhauls={"there": backhaul}))
        with anyio.fail_after(5):
            await near.watch.until(True)
            await near.send(Kind.KEY, b"q")
            await near.receive(Lane.INPUT)
        rows = db.execute(
            "SELECT lanes.lane, channels, out_bytes > 0, back_bytes > 0, sent, received"
            " FROM lanes JOIN carried USING (link, lane) ORDER BY lanes.lane"
        ).fetchall()
    assert ("input", 1, 1, 1, 1, 1) in rows, rows
    assert all(channels == 1 for _lane, channels, *_ in rows), "each lane is one channel: %s" % (rows,)
