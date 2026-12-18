"""
SQL over a station's links, read live.

Each table is an eponymous virtual table (`apsw.ext.make_virtual_module`)
whose rows a Python function makes at query time from the objects the
links already hold. Nothing is copied into SQLite and nothing has to be
kept in step: a query sees the counts as they are when it runs.

    SELECT link, lane, sent, received FROM lanes WHERE connections > 0
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from apsw.ext import VTColumnAccess, make_virtual_module

from .lanes import DELIVERY_OF

if TYPE_CHECKING:
    import apsw

    from .backhaul import Backhaul
    from .link import Link

__all__ = ["Station", "register"]

#: A row's values, in the order of its table's columns.
type Row = tuple[str | int | bool | None, ...]


@dataclass(slots=True)
class Station:
    "What one process holds, by link name: its links and their backhauls."

    links: dict[str, Link] = field(default_factory=dict)
    backhauls: dict[str, Backhaul] = field(default_factory=dict)


class Table:
    "A virtual table's columns, and the function that makes its rows when queried."

    column_access: Final = VTColumnAccess.By_Index

    def __init__(self, columns: tuple[str, ...], rows: Callable[[], Iterator[Row]]) -> None:
        self.columns = columns
        self.rows = rows

    def __call__(self) -> Iterator[Row]:
        return self.rows()


def links(station: Station) -> Iterator[Row]:
    for name, link in station.links.items():
        yield name, link.watch.up, link.watch.ups, link.watch.downs


def lanes(station: Station) -> Iterator[Row]:
    """
    On an ordered lane: `held` counts messages that came early and wait
    for one before them, `ready` those in order that nobody received
    yet, and `unacked` those sent and not acknowledged.
    """
    for name, link in station.links.items():
        for lane, counts in link.counts.items():
            ordered = lane in link.outboxes
            yield (
                name,
                lane,
                DELIVERY_OF[lane],
                link.watch.connections[lane],
                counts.sent,
                counts.received,
                counts.resent,
                len(link.in_order[lane].held) if ordered else None,
                link.ready(lane) if ordered else None,
                len(link.outboxes[lane].unacked) if ordered else None,
            )


def carried(station: Station) -> Iterator[Row]:
    for name, backhaul in station.backhauls.items():
        for lane, each in backhaul.carried.items():
            yield name, lane, each.channels, each.out, each.back, backhaul.refused.get(lane)


TABLES: Final = {
    "links": (("link", "up", "ups", "downs"), links),
    "lanes": (
        ("link", "lane", "delivery", "connections", "sent", "received", "resent", "held", "ready", "unacked"),
        lanes,
    ),
    "carried": (("link", "lane", "channels", "out_bytes", "back_bytes", "refused"), carried),
}


def register(db: apsw.Connection, station: Station) -> None:
    "Make every table of `TABLES` queryable on `db`, over `station` as it is at each query."
    for name, (columns, rows) in TABLES.items():
        make_virtual_module(db, name, Table(columns, lambda rows=rows: rows(station)))
