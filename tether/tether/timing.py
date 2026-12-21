"""
How a dialer counts its hello and silence timeouts: in wall seconds.

A suite on a loaded machine replaces `Patience`, so that a peer that is
slow because it waits for a CPU is not taken for a dead one. pyterm's
suites put in one that forgives the CPU wait of both ends, with
fairclock (`pyterm_pytest.fair_tether`). Lillecarl/pyterm#1147.

The dialer looks `Patience` up on this module each time it dials, so a
replacement here reaches every dialer.
"""

from __future__ import annotations

import time
from typing import NamedTuple

__all__ = ["Mark", "Patience"]


class Mark(NamedTuple):
    "A moment a timeout counts from."

    at: float
    """`time.monotonic()` then."""
    waited: float = 0.0
    """What a replacement had seen the watched processes wait for a CPU by then."""


class Patience:
    "Wall time: `left` is what remains of *seconds* since a `mark`."

    def __init__(self, carrier: object = None) -> None:
        #: The socket or stream the session runs over: `object`, because
        #: any carrier will do. A replacement reads the process at the
        #: other end from it; wall time never does.
        self.carrier = carrier

    def mark(self) -> Mark:
        "Now, to count a timeout from."
        return Mark(time.monotonic())

    def left(self, since: Mark, seconds: float) -> float:
        "What remains of *seconds* counted from *since*; zero or less once they are over."
        return since.at + seconds - time.monotonic()
