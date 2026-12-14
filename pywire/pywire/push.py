"""Push dispatch: a pool calls the least-loaded of its workers, which publish their load on a keyed topic.

A worker serves an `Offer` as a method of its `Calls`, and the offer puts its
`Load` under the method's name on the keyed topic `LOADS`, which the worker's
`Topics` publishes. A pool joins each worker session with the caller's own
`Calls` and `Topics`: pywire's acceptors compete for a session's channels, so
the pool never runs its own.

A pool reads loads a round trip late, so it counts its own calls in flight
beside them, and a burst spreads. The offer still holds its workers to *slots*
itself: a call over that waits at the worker, so a late load or a second pool
never runs more.

A job is a call, so it shares the gaps of calls: each one in flight holds a
lane, and an answer given just as the caller left is lost. A worker that
leaves or loses its session while it runs a job may have run it: the caller
gets `JobLost` and decides, and pywire never runs a job twice. A job that must
not be lost goes through the queue of `pywire.dispatch`.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import msgspec

from pywire.dispatch import Handler, JobFailed, JobLost
from pywire.rpc import CallFailed, Calls, CallUnanswered
from pywire.session import SessionLost
from pywire.signal import Signal
from pywire.topics import KeyedSubscription, KeyedTopic, Topics

LOADS = "~load"
"""The name of the keyed topic on which a worker's offers publish their load."""


class Load(msgspec.Struct, frozen=True):
    slots: int
    taken: int
    """Calls the worker holds: those running and those waiting for a slot."""


class Done(msgspec.Struct, frozen=True, tag="done"):
    payload: bytes


class Lost(msgspec.Struct, frozen=True, tag="lost"):
    """The handler lost a job it passed on, as a node does: it may have run below."""

    message: str


type Outcome = Done | Lost

_encode = msgspec.msgpack.Encoder().encode
_loads = msgspec.msgpack.Decoder(Load)
_outcomes = msgspec.msgpack.Decoder(Outcome)


class Offer:
    """Runs *handler* for the calls of method *name*, *slots* at once, and publishes its load on *loads*.

    Register `handle` as method *name* of the worker's `Calls`, and *loads*
    with the worker's `Topics`. One offer serves every session that does so.
    """

    def __init__(self, loads: KeyedTopic, name: str, handler: Handler, slots: int) -> None:
        self.loads = loads
        self.name = name
        self.handler = handler
        self.slots = slots
        self.taken = 0
        self._limiter = anyio.CapacityLimiter(slots)
        self._publish()

    async def handle(self, payload: bytes) -> bytes:
        """The call's answer: a `Done`, or a `Lost` when the handler raised `JobLost`."""
        self.taken += 1
        self._publish()
        try:
            async with self._limiter:
                return _encode(Done(await self.handler(payload)))
        except JobLost as error:
            return _encode(Lost(str(error)))
        finally:
            self.taken -= 1
            self._publish()

    async def withdraw(self) -> None:
        """Say the offer is gone: pools send it no new job. Calls that arrive anyway still run."""
        self.slots = 0
        await self.loads.remove(self.name)

    def _publish(self) -> None:
        if self.slots:
            self.loads.put_nowait(self.name, _encode(Load(self.slots, self.taken)))


class _Member:
    """One worker of a pool, as the pool sees it."""

    def __init__(self, calls: Calls) -> None:
        self.calls = calls
        self.slots = 0
        self.taken = 0
        self.in_flight: set[anyio.CancelScope] = set()
        """This pool's calls to the worker that have not returned: a published load lags them."""

    def free(self) -> int:
        return self.slots - max(self.taken, len(self.in_flight))


class Pool:
    """Runs each job on the worker of method *name* with the most free slots; equals take turns."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._members: list[_Member] = []
        self._turn = 0
        self._changed = Signal()

    @property
    def workers(self) -> int:
        """Workers that offer *name* now."""
        return len(self._members)

    @asynccontextmanager
    async def joined(self, calls: Calls, topics: Topics) -> AsyncIterator[None]:
        """Send jobs to the peer of *calls* and *topics*, one session, for the life of the block."""
        member = _Member(calls)
        async with topics.subscribe_keyed(LOADS) as loads, anyio.create_task_group() as tasks:
            tasks.start_soon(self._follow, member, loads)
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()
                self._drop(member)

    async def run(self, payload: bytes) -> bytes:
        """The answer of a worker's handler for *payload*. Waits while no worker has a free slot.

        `JobFailed` if the handler raised, `JobLost` if the worker left or lost its session first.
        """
        while (member := self._pick()) is None:
            await self._changed.wait()
        call = anyio.CancelScope()
        member.in_flight.add(call)
        try:
            with call:
                answer = await member.calls.call(self.name, payload)
        except (SessionLost, CallUnanswered) as error:
            raise JobLost(str(error)) from error
        except CallFailed as error:
            raise JobFailed(error.message) from error
        finally:
            member.in_flight.discard(call)
            self._changed.fire()
        if call.cancelled_caught:
            raise JobLost("the worker stopped publishing its load while it held the job")
        outcome = _outcomes.decode(answer)
        if isinstance(outcome, Lost):
            raise JobLost(outcome.message)
        return outcome.payload

    def _pick(self) -> _Member | None:
        count = len(self._members)
        best: _Member | None = None
        for offset in range(count):
            member = self._members[(self._turn + offset) % count]
            if member.free() > 0 and (best is None or member.free() > best.free()):
                best = member
        if best is not None:
            self._turn += 1
        return best

    async def _follow(self, member: _Member, loads: KeyedSubscription) -> None:
        """Keep *member*'s load, until the worker withdraws, leaves or loses its session.

        A worker that ends the subscription may have left `Calls.running`
        first, and a call to it then waits for ever: so its calls in flight end.
        """
        with contextlib.suppress(SessionLost, msgspec.DecodeError):
            async for update in loads:
                if update.key != self.name:
                    continue
                if update.value is None:
                    self._drop(member)
                    continue
                load = _loads.decode(update.value)
                member.slots, member.taken = load.slots, load.taken
                if member not in self._members:
                    self._members.append(member)
                self._changed.fire()
        self._drop(member)
        for call in member.in_flight:
            call.cancel()

    def _drop(self, member: _Member) -> None:
        if member in self._members:
            self._members.remove(member)
            self._changed.fire()
