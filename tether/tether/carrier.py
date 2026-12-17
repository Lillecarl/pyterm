"""What carries lanes between two peers: named byte streams either side opens.

A carrier uses its transport's own streams where it has them, such as SSH
channels or QUIC streams, and an HTTP/2 `Mux` where it has none.

The contract, which `tests/test_carrier.py` holds every carrier to:

- Either side opens a lane, and the other accepts it with its label.
- A lane carries bytes both ways, in order, and each way ends on its own.
- A lane nobody reads stops only itself.
- A lane closed before both ends sent EOF ends the peer's reading. Whether
  that reads as a failure or as EOF depends on the transport: a socket has no
  reset. Layers above mark the end of a lane themselves.
- A lost link breaks every lane and `accept`.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Protocol

import anyio.abc


class Lane(anyio.abc.ByteStream):
    """One byte stream of a carrier."""

    label: str
    """What the opener named the lane."""

    def send_nowait(self, item: bytes) -> bool:
        """`send` if it can finish without waiting. False, and nothing sent, if it cannot or the lane cannot tell."""
        return False


class Carrier(Protocol):
    async def open(self, label: str) -> Lane: ...

    async def accept(self) -> Lane:
        """The next lane the peer opened. Raises `BrokenResourceError` once the link is gone."""
        ...


class Arrivals(Protocol):
    """What a listener takes: each carrier a dialer brings, to enter, use and leave."""

    async def accept(self) -> AbstractAsyncContextManager[Carrier]:
        """The next carrier, whose block closes it. Raises `BrokenResourceError` once the listener is gone."""
        ...
