"""
What a link carries, by lane.

**A lane is one socket on each end, and its own connection.** Order
holds within a lane and nowhere else, so a key never waits behind a file:
they are on different lanes, and nothing one lane queues holds another.
pymux sends everything in one queue, so a key waited seconds behind trees
on 2026-12-08 (Lillecarl/pyterm#1105).

Each kind of message names its lane (`LANE_OF`), and each lane names how
it delivers (`DELIVERY_OF`):

- `ORDERED`: every message, in the order sent.
- `LATEST`: only the newest that has not gone yet. ZeroMQ's `ZMQ_CONFLATE`
  keeps one message in each queue, the newest so far, so a slow link
  skips the stale ones. A receive while newer ones are on their way gives
  an older one, but never one older than it gave before, and the last one
  sent always arrives. It keeps one message for the whole socket, so a
  latest lane carries one kind, and conflate takes single-part messages only.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

__all__ = ["DELIVERY_OF", "HIGH_WATER_OF", "LANE_OF", "Delivery", "Kind", "Lane"]


class Delivery(StrEnum):
    ORDERED = "ordered"
    LATEST = "latest"


class Lane(StrEnum):
    #: What a person types: small, and waited for.
    INPUT = "input"
    #: What a pane draws, in order.
    SCREEN = "screen"
    #: The session tree: only the newest matters.
    STATE = "state"
    #: Files and clipboards: large, and in no hurry.
    BULK = "bulk"


class Kind(StrEnum):
    KEY = "key"
    FRAME = "frame"
    TREE = "tree"
    FILE = "file"


LANE_OF: Final = {
    Kind.KEY: Lane.INPUT,
    Kind.FRAME: Lane.SCREEN,
    Kind.TREE: Lane.STATE,
    Kind.FILE: Lane.BULK,
}

DELIVERY_OF: Final = {
    Lane.INPUT: Delivery.ORDERED,
    Lane.SCREEN: Delivery.ORDERED,
    Lane.STATE: Delivery.LATEST,
    Lane.BULK: Delivery.ORDERED,
}

#: Messages each lane queues before a send waits. A bulk lane holds few,
#: so a file in flight takes little memory and a sender feels the link.
HIGH_WATER_OF: Final = {
    Lane.INPUT: 1000,
    Lane.SCREEN: 1000,
    Lane.STATE: 1,
    Lane.BULK: 8,
}
