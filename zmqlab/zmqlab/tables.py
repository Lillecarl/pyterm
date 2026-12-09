"""
SQL over a station's links, read live.

Each table is an eponymous virtual table (`apsw.ext.make_virtual_module`)
whose rows a Python function makes at query time from the objects the
links already hold. Nothing is copied into SQLite and nothing has to be
kept in step: a query sees the counts as they are when it runs.

    SELECT link, lane, sent, received FROM lanes WHERE up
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
    from .watch import LinkWatch

__all__ = ["Station", "register"]

#: A row's values, in the order of its table's columns.
type Row = tuple[str | int | bool | None, ...]


@dataclass(slots=True)
class Station:
    "What one process holds, by link name: its links, their watches and their backhauls."

    links: dict[str, Link] = field(default_factory=dict)
    watches: dict[str, LinkWatch] = field(default_factory=dict)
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
    for name in station.links:
        watch = station.watches.get(name)
        if watch is None:
            yield name, None, None, None
        else:
            yield name, watch.up, watch.ups, watch.downs


def lanes(station: Station) -> Iterator[Row]:
    """
    `held` counts messages that came early and wait for one before them;
    `ready` counts those in order that no reader took yet.
    """
    for name, link in station.links.items():
        watch = station.watches.get(name)
        for lane, counts in link.counts.items():
            up = None if watch is None else watch.lanes_up[lane]
            in_order = link.in_order.get(lane)
            held = None if in_order is None else len(in_order.held)
            ready = len(link.ready[lane]) if lane in link.ready else None
            yield name, lane, DELIVERY_OF[lane], up, counts.sent, counts.received, held, ready


def carried(station: Station) -> Iterator[Row]:
    for name, backhaul in station.backhauls.items():
        for lane, each in backhaul.carried.items():
            yield name, lane, each.channels, each.out, each.back, backhaul.refused.get(lane)


TABLES: Final = {
    "links": (("link", "up", "ups", "downs"), links),
    "lanes": (("link", "lane", "delivery", "up", "sent", "received", "held", "ready"), lanes),
    "carried": (("link", "lane", "channels", "out_bytes", "back_bytes", "refused"), carried),
}


def register(db: apsw.Connection, station: Station) -> None:
    "Make every table of `TABLES` queryable on `db`, over `station` as it is at each query."
    for name, (columns, rows) in TABLES.items():
        make_virtual_module(db, name, Table(columns, lambda rows=rows: rows(station)))
