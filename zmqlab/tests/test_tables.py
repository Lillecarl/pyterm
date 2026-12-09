"""
SQL over live links (`zmqlab.tables`): the same query asked twice sees
what changed between, with nothing copied into SQLite.
"""

from __future__ import annotations

import anyio
import apsw
from test_backhaul import over_ssh
from test_watch import watched

from zmqlab.lanes import Kind, Lane
from zmqlab.link import End, Link
from zmqlab.tables import Station, register


def a_database(station: Station) -> apsw.Connection:
    db = apsw.Connection(":memory:")
    register(db, station)
    return db


async def test_a_query_sees_the_link_as_it_is_now(context, tmp_path):
    binds = Link(context, tmp_path / "link", End.BINDS)
    dials = Link(context, tmp_path / "link", End.DIALS)
    async with watched(binds) as watch:
        station = Station(links={"near": dials, "far": binds}, watches={"far": watch})
        db = a_database(station)
        counts = "SELECT link, sent, received FROM lanes WHERE lane = ? ORDER BY link"

        assert db.execute("SELECT link, up FROM links ORDER BY link").fetchall() == [("far", 0), ("near", None)]
        assert db.execute(counts, (Lane.INPUT,)).fetchall() == [("far", 0, 0), ("near", 0, 0)]

        with anyio.fail_after(5):
            await watch.until(True)
            for key in b"abc":
                await dials.send(Kind.KEY, bytes([key]))
            for _ in range(3):
                await binds.receive(Lane.INPUT)

        assert db.execute("SELECT up, ups FROM links WHERE link = 'far'").fetchall() == [(1, 1)]
        assert db.execute(counts, (Lane.INPUT,)).fetchall() == [("far", 0, 3), ("near", 3, 0)]
        latest = db.execute("SELECT held FROM lanes WHERE delivery = 'latest'").fetchall()
        assert latest == [(None,), (None,)], "a latest lane numbers nothing, so it holds nothing back"
    dials.close()
    binds.close()


async def test_a_query_sees_what_each_lane_carried_over_ssh(context, tmp_path, ssh_connect):
    async with over_ssh(context, tmp_path, ssh_connect) as (near, backhaul, _ssh), watched(near) as watch:
        db = a_database(Station(links={"there": near}, watches={"there": watch}, backhauls={"there": backhaul}))
        with anyio.fail_after(5):
            await watch.until(True)
            await near.send(Kind.KEY, b"q")
            await near.receive(Lane.INPUT)
        rows = db.execute(
            "SELECT lanes.lane, channels, out_bytes > 0, back_bytes > 0, sent, received"
            " FROM lanes JOIN carried USING (link, lane) ORDER BY lanes.lane"
        ).fetchall()
    assert ("input", 1, 1, 1, 1, 1) in rows, rows
    assert all(channels == 1 for _lane, channels, *_ in rows), "each lane is one channel: %s" % (rows,)
