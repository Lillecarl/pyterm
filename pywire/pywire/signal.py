"""A wakeup that can fire many times."""

from __future__ import annotations

import anyio


class Signal:
    """Wakes every task waiting at the moment it fires.

    A waiter checks its condition, waits, and checks again: a fire carries no
    value, and one fire may serve several changes.
    """

    def __init__(self) -> None:
        self._event = anyio.Event()

    def fire(self) -> None:
        self._event.set()
        self._event = anyio.Event()

    async def wait(self) -> None:
        await self._event.wait()
