"""Work dispatch over sessions: workers pull jobs from a queue, and send each result back.

A worker opens one ordered channel per queue, labelled `~work/<name>`, and
says how many jobs it runs at once. The queue sends a job only to a worker
with a free slot, and the worker sends the job's result on the same channel.
One channel per worker, not one per free slot, so parked slots hold no lanes.

A job leased to a worker stays the queue's until its result arrives. A
worker that leaves without one, or whose session is lost, may have run the
job: the submitter gets `JobLost` and decides, and tether never runs a job
twice. A worker that stops with `stop` takes no new job and finishes the ones
it holds, so it loses none.

A node in a graph of workers is both sides: its handler submits to a queue
that its own workers pull from.
"""

from __future__ import annotations

import contextlib
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from enum import Enum

import anyio
import anyio.abc
import msgspec

from tether.session import ENVELOPE, AnyChannel, Channel, Session, SessionLost
from tether.signal import Signal
from tether.wire import RESERVED, Kind

WORK = RESERVED + "work"
"""The pattern of a worker's channel's label."""

GONE = (SessionLost, anyio.ClosedResourceError)


def label(name: str) -> str:
    return "%s/%s" % (WORK, name)


class Want(msgspec.Struct, frozen=True, tag="want"):
    """Worker to queue: *slots* more jobs at once, or fewer when negative."""

    slots: int


class Job(msgspec.Struct, frozen=True, tag="job"):
    job: int
    payload: bytes


class Cancel(msgspec.Struct, frozen=True, tag="cancel"):
    """Queue to worker: the submitter left, so stop the job."""

    job: int


class Done(msgspec.Struct, frozen=True, tag="done"):
    job: int
    payload: bytes


class Raised(msgspec.Struct, frozen=True, tag="raised"):
    job: int
    message: str


class Lost(msgspec.Struct, frozen=True, tag="lost"):
    """The handler lost a job it passed on, as a node does: it may have run below."""

    job: int
    message: str


class Cancelled(msgspec.Struct, frozen=True, tag="cancelled"):
    job: int


class Stop(msgspec.Struct, frozen=True, tag="stop"):
    """Worker to queue: send no more jobs."""


class Stopped(msgspec.Struct, frozen=True, tag="stopped"):
    """Queue to worker: no job follows."""


type FromWorker = Want | Done | Raised | Lost | Cancelled | Stop
type ToWorker = Job | Cancel | Stopped
type Finished = Done | Raised | Lost | Cancelled
type Outcome = Done | Raised | Lost

_encode = msgspec.msgpack.Encoder().encode
_from_worker = msgspec.msgpack.Decoder(FromWorker)
_to_worker = msgspec.msgpack.Decoder(ToWorker)

Handler = Callable[[bytes], Awaitable[bytes]]
"""Runs one job: takes its payload, returns its result."""


class Slots:
    """How many jobs a worker runs at once, which its owner may change while `Dispatch.work` runs.

    A lower value takes no job from the worker: the ones held finish, and the
    queue sends a new one only once fewer than *value* are held.
    """

    def __init__(self, value: int) -> None:
        self._value = _counted(value)
        self.changed = Signal()

    @property
    def value(self) -> int:
        return self._value

    @value.setter
    def value(self, value: int) -> None:
        self._value = _counted(value)
        self.changed.fire()


def _counted(value: int) -> int:
    if value < 0:
        raise ValueError("slots cannot be negative: %d" % (value,))
    return value


class JobFailed(Exception):
    """The worker's handler raised."""


class JobLost(Exception):
    """The worker left or lost its session while it held the job, which so may have run."""


class State(Enum):
    QUEUED = "queued"
    SENDING = "sending"
    LEASED = "leased"
    FINISHED = "finished"


class _Job:
    def __init__(self, number: int, payload: bytes) -> None:
        self.number = number
        self.payload = payload
        self.state = State.QUEUED
        self.worker: _Worker | None = None
        self.cancelled = False
        self.outcome: Outcome | None = None
        self.finished = anyio.Event()

    def finish(self, outcome: Outcome) -> None:
        self.state = State.FINISHED
        self.outcome = outcome
        self.finished.set()


class _Worker:
    """The queue's view of one worker's channel."""

    def __init__(self, channel: Channel) -> None:
        self.channel = channel
        self.slots = 0
        self.stopping = False
        """It asked for no more jobs."""
        self.stopped = False
        """The queue told it no job follows."""
        self.jobs: dict[int, _Job] = {}
        self.cancels: deque[int] = deque()
        """Jobs to cancel on the worker: the submitter left after the job was sent."""


class Queue:
    """Jobs for workers that pull. Belongs to no session: it feeds every one that runs `Dispatch.running` with it."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._pending: deque[_Job] = deque()
        self._numbers = 0
        self._changed = Signal()
        self._workers: set[_Worker] = set()

    @property
    def workers(self) -> int:
        """Workers connected now."""
        return len(self._workers)

    async def run(self, payload: bytes) -> bytes:
        """The result of one job, run by the first worker with a free slot.

        `JobFailed` if the handler raised, `JobLost` if the worker went while
        it held the job. Cancelling `run` cancels the job.
        """
        self._numbers += 1
        job = _Job(self._numbers, payload)
        self._pending.append(job)
        self._changed.fire()
        try:
            await job.finished.wait()
        finally:
            if job.state is not State.FINISHED:
                self._cancel(job)
        match job.outcome:
            case Done(payload=result):
                return result
            case Raised(message=message):
                raise JobFailed(message)
            case Lost(message=message):
                raise JobLost(message)
            case None:
                raise RuntimeError("a finished job has an outcome")

    def _cancel(self, job: _Job) -> None:
        job.cancelled = True
        match job.state:
            case State.QUEUED:
                self._pending.remove(job)
                job.state = State.FINISHED
            case State.LEASED if job.worker is not None:
                job.worker.cancels.append(job.number)
                self._changed.fire()
            case _:
                pass

    async def _serve(self, worker: _Worker) -> None:
        """Feed *worker* and read its results, until it leaves. Jobs it still holds then are lost."""
        self._workers.add(worker)
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._feed, worker)
                await self._read(worker)
                tasks.cancel_scope.cancel()
        finally:
            self._workers.discard(worker)
            for job in worker.jobs.values():
                if not job.cancelled:
                    job.finish(Lost(job.number, "the worker left while it held job %d" % (job.number,)))
            worker.jobs.clear()

    async def _read(self, worker: _Worker) -> None:
        """Until the worker's `End`. A message that does not decode counts as the worker leaving."""
        with contextlib.suppress(SessionLost, anyio.EndOfStream, msgspec.DecodeError):
            while True:
                match _from_worker.decode(await worker.channel.receive()):
                    case Want(slots=slots):
                        worker.slots += slots
                    case Stop():
                        worker.stopping = True
                    case Done(job=number) | Raised(job=number) | Lost(job=number) | Cancelled(job=number) as finished:
                        worker.slots += 1
                        job = worker.jobs.pop(number, None)
                        if job is not None and not isinstance(finished, Cancelled):
                            job.finish(finished)
                self._changed.fire()

    async def _feed(self, worker: _Worker) -> None:
        """Send jobs to free slots, until the worker stops. Cancels go on after: it still holds jobs."""
        with contextlib.suppress(*GONE):
            while True:
                while not (
                    worker.cancels or (not worker.stopped and (worker.stopping or (worker.slots > 0 and self._pending)))
                ):
                    await self._changed.wait()
                if worker.cancels:
                    await worker.channel.send(_encode(Cancel(worker.cancels.popleft())))
                elif worker.stopping:
                    await worker.channel.send(_encode(Stopped()))
                    worker.stopped = True
                    self._changed.fire()
                else:
                    await self._lease(worker, self._pending.popleft())

    async def _lease(self, worker: _Worker, job: _Job) -> None:
        """Send *job* to *worker*. A send that fails sent nothing, so the job goes back to the front."""
        job.state = State.SENDING
        job.worker = worker
        worker.slots -= 1
        worker.jobs[job.number] = job
        try:
            await worker.channel.send(_encode(Job(job.number, job.payload)))
        except ValueError as error:
            del worker.jobs[job.number]
            worker.slots += 1
            job.finish(Raised(job.number, str(error)))
            return
        except BaseException:
            del worker.jobs[job.number]
            worker.slots += 1
            job.worker = None
            if job.cancelled:
                job.state = State.FINISHED
            else:
                job.state = State.QUEUED
                self._pending.appendleft(job)
            self._changed.fire()
            raise
        job.state = State.LEASED
        if job.cancelled:
            worker.cancels.append(job.number)


class Dispatch:
    """Feeds *queues* to the peer's workers, and runs workers that pull from the peer's queues."""

    def __init__(self, session: Session, queues: Iterable[Queue], tasks: anyio.abc.TaskGroup) -> None:
        self.session = session
        self.queues = {queue.name: queue for queue in queues}
        self._tasks = tasks

    @classmethod
    @asynccontextmanager
    async def running(cls, session: Session, queues: Iterable[Queue] = ()) -> AsyncIterator[Dispatch]:
        """Feed for the life of the block. On exit, the jobs the peer's workers hold are lost."""
        async with anyio.create_task_group() as tasks:
            dispatch = cls(session, queues, tasks)
            tasks.start_soon(dispatch._serve)
            try:
                yield dispatch
            finally:
                tasks.cancel_scope.cancel()

    async def work(self, name: str, handler: Handler, slots: int | Slots, stop: anyio.Event | None = None) -> None:
        """Run the peer's queue *name*'s jobs, *slots* at once, until *stop* is set and the jobs held are done.

        *slots* as a `Slots` may change while this runs.
        Cancelling `work` cancels the jobs held, and their submitters get `JobLost`.
        `SessionLost` if the session goes first.
        """
        slots = slots if isinstance(slots, Slots) else Slots(slots)
        pull = _Pull(self.session, await self.session.open_reserved(label(name)), handler)
        try:
            await pull.run(slots, stop)
        finally:
            pull.channel.close()
            self._tasks.start_soon(_drain, pull.channel)

    async def _serve(self) -> None:
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while True:
                channel = await self.session.accept_reserved(WORK)
                self._tasks.start_soon(self._feed, channel)

    async def _feed(self, channel: AnyChannel) -> None:
        queue = self.queues.get(channel.label.partition("/")[2])
        try:
            if queue is not None and isinstance(channel, Channel) and channel.kind is Kind.ORDERED:
                await queue._serve(_Worker(channel))
            await _drain(channel)
        finally:
            channel.close()


class _Pull:
    """A worker's side of one queue: the jobs it runs, and why it ends."""

    def __init__(self, session: Session, channel: Channel, handler: Handler) -> None:
        self.session = session
        self.channel = channel
        self.handler = handler
        self.running: dict[int, anyio.CancelScope] = {}
        self.changed = Signal()
        self.stopped = False
        """The queue sends no more jobs."""
        self.ended = False
        """The queue left."""
        self.lost: SessionLost | None = None

    async def run(self, slots: Slots, stop: anyio.Event | None) -> None:
        """Until the queue leaves, or it stopped and the jobs held are done.

        The reason goes through attributes and not out of the task group, so
        `SessionLost` reaches the caller bare and not in an `ExceptionGroup`.
        """
        said = slots.value
        await self.channel.send(_encode(Want(said)))
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._read, tasks)
            tasks.start_soon(self._say_slots, slots, said)
            if stop is not None:
                tasks.start_soon(self._stop_when, stop)
            while not (self.ended or self.lost or (self.stopped and not self.running)):
                await self.changed.wait()
            tasks.cancel_scope.cancel()
        if self.lost is not None:
            raise self.lost

    async def _read(self, tasks: anyio.abc.TaskGroup) -> None:
        try:
            while True:
                match _to_worker.decode(await self.channel.receive()):
                    case Job() as job:
                        self.running[job.job] = anyio.CancelScope()
                        tasks.start_soon(self._run, job)
                    case Cancel(job=number) if number in self.running:
                        self.running[number].cancel()
                    case Stopped():
                        self.stopped = True
                    case _:
                        pass
                self.changed.fire()
        except SessionLost as error:
            self.lost = error
        except anyio.EndOfStream, msgspec.DecodeError:
            self.ended = True
        self.changed.fire()

    async def _run(self, job: Job) -> None:
        """Run *job* and send how it ended. It counts as held until that is sent."""
        try:
            finished: Finished = Cancelled(job.job)
            with self.running[job.job]:
                try:
                    finished = Done(job.job, await self.handler(job.payload))
                except JobLost as error:
                    finished = Lost(job.job, str(error))
                except Exception as error:
                    finished = Raised(job.job, repr(error))
            encoded = _encode(finished)
            if len(encoded) + ENVELOPE > self.session.settings.message_limit:
                encoded = _encode(Raised(job.job, "a result of %d bytes, over the message limit" % (len(encoded),)))
            with contextlib.suppress(*GONE):
                await self.channel.send(encoded)
        finally:
            del self.running[job.job]
            self.changed.fire()

    async def _say_slots(self, slots: Slots, said: int) -> None:
        """Each change of *slots*, as the difference from what the queue was told."""
        with contextlib.suppress(*GONE):
            while True:
                while slots.value == said:
                    await slots.changed.wait()
                value = slots.value
                await self.channel.send(_encode(Want(value - said)))
                said = value

    async def _stop_when(self, stop: anyio.Event) -> None:
        await stop.wait()
        with contextlib.suppress(*GONE):
            await self.channel.send(_encode(Stop()))


async def _drain(channel: AnyChannel) -> None:
    """Read *channel* to the peer's `End`, so the session can forget it."""
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel.receive()
