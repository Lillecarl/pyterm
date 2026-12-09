"""
Order on an ordered lane across a reconnect.

ZeroMQ keeps order within one connection only. A peer that freezes and
comes back has an old connection and a new one, and the binding DEALER
takes from both in turn (`tests/test_watch.py`). So each ordered message
carries who sent it and its number on the lane, and the receiver puts
them back in order.

A ROUTER with `ZMQ_ROUTER_HANDOVER` does not replace this: the old
connection still holds messages sent before the new one, so it either
hands them over late or drops them.
"""

from __future__ import annotations

import secrets
import struct
from dataclasses import dataclass, field

__all__ = ["HEADER", "InOrder", "Numbered", "Numbering"]

#: The sender (random per run of it) and the message's number on its lane.
HEADER = struct.Struct("!QQ")


@dataclass(slots=True)
class Numbering:
    "Numbers one lane's messages as they are sent."

    sender: int = field(default_factory=lambda: secrets.randbits(64))
    sent: int = 0

    def next_header(self) -> bytes:
        header = HEADER.pack(self.sender, self.sent)
        self.sent += 1
        return header


@dataclass(frozen=True, slots=True)
class Numbered[T]:
    sender: int
    number: int
    item: T


@dataclass(slots=True)
class InOrder[T]:
    """
    Gives one lane's messages back in the order they were sent.

    A message from another sender means the peer started again: what it
    sent before is gone with it, so numbering starts over. A message
    already given back is a duplicate and is dropped.
    """

    sender: int | None = None
    expected: int = 0
    held: dict[int, T] = field(default_factory=dict)

    def arrived(self, message: Numbered[T]) -> list[T]:
        "What is now ready, in order, after this message arrived."
        if message.sender != self.sender:
            self.sender, self.expected, self.held = message.sender, 0, {}
        if message.number >= self.expected:
            self.held[message.number] = message.item
        ready: list[T] = []
        while self.expected in self.held:
            ready.append(self.held.pop(self.expected))
            self.expected += 1
        return ready
