"""A wakeup that can fire many times."""

from __future__ import annotations

import anyio


class Signal:
    """Wakes every task waiting at the moment it fires.

    A waiter checks its condition, waits, and checks again: a fire carries no
    value, and one fire may serve several changes.
    """

    __slots__ = ("_event",)

    def __init__(self) -> None:
        # Made by the first waiter: most fires find nobody waiting, and an event costs one each.
        self._event: anyio.Event | None = None

    def fire(self) -> None:
        if self._event is not None:
            self._event.set()
            self._event = None

    async def wait(self) -> None:
        if self._event is None:
            self._event = anyio.Event()
        await self._event.wait()
