"""
Delivery on an ordered lane that survives a reconnect: every message
once, in the order it was sent.

ZeroMQ gives neither across a reconnect. Measured with a peer frozen
until heartbeats dropped it (`tests/test_watch.py`):

- **Order.** The binding DEALER holds the old connection and the new one
  at once and takes from both in turn: `0..11, 20, 12, 21, 13, ...`.
- **Loss.** The frozen end's first sends after it wakes go into the old
  connection, which the other end already closed, and are gone. Seen in
  2 runs of 10 with 10 and 300 messages per phase.

So each message carries its sender, the sender's oldest unacknowledged
number (`base`) and its own number. The receiver gives messages back in
order, drops duplicates, and acknowledges how far it got, and whether
something later waits on a gap. The sender keeps what is not
acknowledged and sends it again (`zmqlab.link`).

A receiver that does not know the sender starts at `base`: the sender
still holds everything from there, so a receiver that restarted misses
nothing its peer still has. A new sender (one that restarted) starts
the numbering over.
"""

from __future__ import annotations

import secrets
import struct
from dataclasses import dataclass, field

__all__ = ["ACK", "DATA", "Ack", "InOrder", "Numbered", "Outbox"]

#: A message's first frame: sender, base, number.
DATA = struct.Struct("!QQQ")
#: An acknowledgement, a frame of its own: sender, the next number wanted,
#: and whether later ones wait for it.
ACK = struct.Struct("!QQ?")


@dataclass(frozen=True, slots=True)
class Numbered[T]:
    sender: int
    base: int
    number: int
    item: T


@dataclass(frozen=True, slots=True)
class Ack:
    """
    Everything `sender` numbered below `expected` arrived. `gap` says a
    later one arrived too, so `expected` was lost: the sender should send
    again without waiting.
    """

    sender: int
    expected: int
    gap: bool = False


@dataclass(slots=True)
class Outbox[T]:
    "One lane's sent messages, until the receiver acknowledges them."

    sender: int = field(default_factory=lambda: secrets.randbits(64))
    sent: int = 0
    unacked: dict[int, T] = field(default_factory=dict)

    @property
    def base(self) -> int:
        return next(iter(self.unacked), self.sent)

    def numbered(self, item: T) -> Numbered[T]:
        "Number `item` and keep it until it is acknowledged."
        number = self.sent
        self.unacked[number] = item
        self.sent += 1
        return Numbered(self.sender, self.base, number, item)

    def acked(self, ack: Ack) -> bool:
        "Forget what `ack` covers. True if that was anything."
        if ack.sender != self.sender:
            return False
        done = [number for number in self.unacked if number < ack.expected]
        for number in done:
            del self.unacked[number]
        return bool(done)

    def again(self) -> list[Numbered[T]]:
        "Everything not acknowledged, oldest first, to send again."
        base = self.base
        return [Numbered(self.sender, base, number, item) for number, item in self.unacked.items()]


@dataclass(slots=True)
class InOrder[T]:
    "Gives one lane's messages back once each, in the order they were sent."

    sender: int | None = None
    expected: int = 0
    held: dict[int, T] = field(default_factory=dict)

    def arrived(self, message: Numbered[T]) -> list[T]:
        "What is now ready, in order, after this message arrived."
        if message.sender != self.sender:
            self.sender, self.expected, self.held = message.sender, message.base, {}
        elif message.base > self.expected:
            # The sender no longer holds what is below its base.
            self.held = {number: item for number, item in self.held.items() if number >= message.base}
            self.expected = message.base
        if message.number >= self.expected:
            self.held[message.number] = message.item
        ready: list[T] = []
        while self.expected in self.held:
            ready.append(self.held.pop(self.expected))
            self.expected += 1
        return ready

    @property
    def ack(self) -> Ack | None:
        return None if self.sender is None else Ack(self.sender, self.expected, bool(self.held))
