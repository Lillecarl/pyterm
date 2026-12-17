"""What dispatch promises: a worker runs at most its slots, each job runs once, and a lost one says so."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Awaitable

import anyio
import pytest
from test_rpc import close, leave_nothing_behind
from test_session import Sessions, a_session_over

from pywire.dispatch import (
    Cancel,
    Dispatch,
    Job,
    JobFailed,
    JobLost,
    Queue,
    Slots,
    State,
    Want,
    _encode,
    _Job,
    _to_worker,
    _Worker,
    label,
)
from pywire.session import Channel, SessionLost, Settings


async def echo(payload: bytes) -> bytes:
    return payload.upper()


async def test_a_worker_runs_each_job_and_sends_its_result_back(carrier: str) -> None:
    queue = Queue("jobs")
    results: dict[int, bytes] = {}
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            stop = anyio.Event()
            tasks.start_soon(dispatch.work, "jobs", echo, 2, stop)

            async def submit(number: int) -> None:
                results[number] = await queue.run(b"job %d" % (number,))

            async with anyio.create_task_group() as submitters:
                for number in range(20):
                    submitters.start_soon(submit, number)
            stop.set()
        assert results == {number: b"JOB %d" % (number,) for number in range(20)}


async def test_a_worker_runs_no_more_jobs_at_once_than_its_slots() -> None:
    queue = Queue("jobs")
    running = 0
    most = 0

    async def slow(payload: bytes) -> bytes:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await anyio.sleep(0.01)
        running -= 1
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", slow, 3)
            async with anyio.create_task_group() as submitters:
                for number in range(30):
                    submitters.start_soon(queue.run, b"%d" % (number,))
            tasks.cancel_scope.cancel()
    assert most == 3


async def test_one_job_goes_to_one_of_two_parked_workers() -> None:
    queue = Queue("jobs")
    ran: list[str] = []

    def named(name: str):
        async def handler(payload: bytes) -> bytes:
            ran.append(name)
            return payload

        return handler

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as first,
            a_session_over("mux-inproc") as second,
            Dispatch.running(first.listener, [queue]),
            Dispatch.running(second.listener, [queue]),
            Dispatch.running(first.dialer) as first_dispatch,
            Dispatch.running(second.dialer) as second_dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(first_dispatch.work, "jobs", named("first"), 1)
            tasks.start_soon(second_dispatch.work, "jobs", named("second"), 1)
            while queue.workers < 2:
                await queue._changed.wait()
            assert await queue.run(b"one") == b"one"
            await anyio.sleep(0.05)
            assert len(ran) == 1
            tasks.cancel_scope.cancel()


async def test_a_worker_that_lowers_its_slots_finishes_what_it_holds_and_then_runs_fewer() -> None:
    queue = Queue("jobs")
    slots = Slots(3)
    release = anyio.Event()
    running = 0
    most_after = 0
    lowered = False

    async def gated(payload: bytes) -> bytes:
        nonlocal running, most_after
        running += 1
        if lowered:
            most_after = max(most_after, running)
        await release.wait()
        await anyio.sleep(0.005)
        running -= 1
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", gated, slots)
            async with anyio.create_task_group() as submitters:
                for number in range(10):
                    submitters.start_soon(queue.run, b"%d" % (number,))
                await anyio.wait_all_tasks_blocked()
                assert running == 3
                slots.value = 1
                lowered = True
                await anyio.wait_all_tasks_blocked()
                release.set()
            assert most_after == 1, "the three held finish before a new one starts, and then one at a time"
            tasks.cancel_scope.cancel()


async def test_a_worker_that_lowers_its_slots_runs_one_at_a_time_once_the_held_are_done() -> None:
    queue = Queue("jobs")
    slots = Slots(3)
    running = 0
    most = 0

    async def counted(payload: bytes) -> bytes:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await anyio.sleep(0.005)
        running -= 1
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", counted, slots)
            while not any(worker.slots for worker in queue._workers):
                await queue._changed.wait()
            slots.value = 1
            while not any(worker.slots == 1 for worker in queue._workers):
                await queue._changed.wait()
            async with anyio.create_task_group() as submitters:
                for number in range(10):
                    submitters.start_soon(queue.run, b"%d" % (number,))
            assert most == 1
            slots.value = 4
            while not any(worker.slots == 4 for worker in queue._workers):
                await queue._changed.wait()
            most = 0
            async with anyio.create_task_group() as submitters:
                for number in range(10):
                    submitters.start_soon(queue.run, b"%d" % (number,))
            assert most == 4
            tasks.cancel_scope.cancel()


def test_slots_cannot_be_negative() -> None:
    with pytest.raises(ValueError, match="negative"):
        Slots(-1)
    slots = Slots(1)
    with pytest.raises(ValueError, match="negative"):
        slots.value = -1
    assert slots.value == 1


async def test_a_handler_that_raises_fails_the_job_and_frees_the_slot() -> None:
    queue = Queue("jobs")

    async def picky(payload: bytes) -> bytes:
        if payload == b"bad":
            raise ValueError("no")
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", picky, 1)
            with pytest.raises(JobFailed, match="no"):
                await queue.run(b"bad")
            assert await queue.run(b"good") == b"good"
            tasks.cancel_scope.cancel()


async def test_a_submitter_that_leaves_cancels_its_job_queued_or_running() -> None:
    queue = Queue("jobs")
    started, cancelled = anyio.Event(), anyio.Event()
    ran: list[bytes] = []

    async def parked(payload: bytes) -> bytes:
        ran.append(payload)
        if payload == b"park":
            started.set()
            try:
                await anyio.sleep_forever()
            finally:
                cancelled.set()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", parked, 1)
            async with anyio.create_task_group() as submitters:
                submitters.start_soon(queue.run, b"park")
                await started.wait()
                submitters.start_soon(queue.run, b"queued")
                await anyio.lowlevel.checkpoint()
                submitters.cancel_scope.cancel()
            await cancelled.wait()
            assert await queue.run(b"after") == b"after"
            assert ran == [b"park", b"after"]
            tasks.cancel_scope.cancel()


async def test_a_worker_that_leaves_holding_a_job_loses_it_and_another_runs_the_rest() -> None:
    queue = Queue("jobs")
    started = anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        await anyio.sleep_forever()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            with anyio.CancelScope() as leaving:
                tasks.start_soon(_cancellable, leaving, dispatch.work("jobs", parked, 1))
            async with anyio.create_task_group() as submitters:
                lost: list[BaseException] = []

                async def held() -> None:
                    try:
                        await queue.run(b"held")
                    except JobLost as error:
                        lost.append(error)

                submitters.start_soon(held)
                await started.wait()
                result: list[bytes] = []

                async def queued() -> None:
                    result.append(await queue.run(b"queued"))

                submitters.start_soon(queued)
                await anyio.lowlevel.checkpoint()
                leaving.cancel()
                tasks.start_soon(dispatch.work, "jobs", echo, 1)
            assert len(lost) == 1
            assert result == [b"QUEUED"]
            tasks.cancel_scope.cancel()
            await leave_nothing_behind(sessions)


async def _cancellable(scope: anyio.CancelScope, work: Awaitable[None]) -> None:
    with scope:
        await work


async def test_a_lost_session_loses_the_jobs_its_worker_held() -> None:
    queue = Queue("jobs")
    started = anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        await anyio.sleep_forever()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(_raises_session_lost, dispatch.work("jobs", parked, 1))
            async with anyio.create_task_group() as submitters:
                submitters.start_soon(_lost, queue)
                await started.wait()
                await close(sessions.dialer)
            assert queue.workers == 0


async def test_a_lost_session_ends_an_idle_worker_with_session_lost_itself() -> None:
    queue = Queue("jobs")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(_raises_session_lost, dispatch.work("jobs", echo, 1))
            while not queue.workers:
                await queue._changed.wait()
            await close(sessions.dialer)


async def _raises_session_lost(work: Awaitable[None]) -> None:
    """Not wrapped in an `ExceptionGroup`: `pytest.raises` matches only the bare exception."""
    with pytest.raises(SessionLost):
        await work


async def _lost(queue: Queue) -> None:
    with pytest.raises(JobLost):
        await queue.run(b"held")


async def test_a_worker_told_to_stop_finishes_what_it_holds_and_takes_nothing_new() -> None:
    queue = Queue("jobs")
    release = anyio.Event()
    started = 0
    both = anyio.Event()

    async def gated(payload: bytes) -> bytes:
        nonlocal started
        started += 1
        if started == 2:
            both.set()
        await release.wait()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            stop = anyio.Event()
            stopped = anyio.Event()

            async def stopping_worker() -> None:
                await dispatch.work("jobs", gated, 2, stop)
                stopped.set()

            tasks.start_soon(stopping_worker)
            results: list[bytes] = []
            second, third = anyio.Event(), anyio.Event()

            async def submit(payload: bytes) -> None:
                results.append(await queue.run(payload))
                {2: second, 3: third}.get(len(results), anyio.Event()).set()

            tasks.start_soon(submit, b"a")
            tasks.start_soon(submit, b"b")
            await both.wait()
            stop.set()
            await anyio.sleep(0.05)
            tasks.start_soon(submit, b"c")
            await anyio.sleep(0.05)
            release.set()
            await stopped.wait()
            await second.wait()
            assert sorted(results) == [b"a", b"b"]
            tasks.start_soon(dispatch.work, "jobs", echo, 1)
            await third.wait()
            assert results[2] == b"C"
            tasks.cancel_scope.cancel()


async def test_a_node_pulls_from_the_queue_above_and_feeds_the_workers_below() -> None:
    top, below = Queue("builds"), Queue("builds")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as upper,
            a_session_over("mux-inproc") as lower,
            Dispatch.running(upper.listener, [top]),
            Dispatch.running(upper.dialer) as node,
            Dispatch.running(lower.listener, [below]),
            Dispatch.running(lower.dialer) as leaf,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(node.work, "builds", below.run, 4)
            tasks.start_soon(leaf.work, "builds", echo, 2)
            results: list[bytes] = []

            async def submit(number: int) -> None:
                results.append(await top.run(b"drv %d" % (number,)))

            async with anyio.create_task_group() as submitters:
                for number in range(10):
                    submitters.start_soon(submit, number)
            assert sorted(results) == sorted(b"DRV %d" % (number,) for number in range(10))
            tasks.cancel_scope.cancel()


async def test_a_job_lost_below_a_node_is_lost_at_the_top_too() -> None:
    """Not `JobFailed`: the leaf may have run it, and only the top's submitter can decide."""
    top, middle, below = Queue("builds"), Queue("builds"), Queue("builds")
    started = anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        await anyio.sleep_forever()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as first,
            a_session_over("mux-inproc") as second,
            a_session_over("mux-inproc") as third,
            Dispatch.running(first.listener, [top]),
            Dispatch.running(first.dialer) as upper_node,
            Dispatch.running(second.listener, [middle]),
            Dispatch.running(second.dialer) as lower_node,
            Dispatch.running(third.listener, [below]),
            Dispatch.running(third.dialer) as leaf,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(upper_node.work, "builds", middle.run, 1)
            tasks.start_soon(lower_node.work, "builds", below.run, 1)
            tasks.start_soon(_raises_session_lost, leaf.work("builds", parked, 1))
            async with anyio.create_task_group() as submitters:
                submitters.start_soon(_lost, top)
                await started.wait()
                await close(third.dialer)
            tasks.cancel_scope.cancel()


async def test_a_submitter_that_leaves_while_its_worker_stops_still_cancels_its_job() -> None:
    queue = Queue("jobs")
    started, cancelled = anyio.Event(), anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        try:
            await anyio.sleep_forever()
        finally:
            cancelled.set()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            stop = anyio.Event()
            tasks.start_soon(dispatch.work, "jobs", parked, 1, stop)
            async with anyio.create_task_group() as submitters:
                submitters.start_soon(queue.run, b"park")
                await started.wait()
                stop.set()
                while not all(worker.stopped for worker in queue._workers):
                    await queue._changed.wait()
                submitters.cancel_scope.cancel()
            await cancelled.wait()


async def test_a_job_over_the_worker_s_message_limit_fails_and_the_next_runs() -> None:
    queue = Queue("jobs")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(message_limit=1000)) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", echo, 1)
            with pytest.raises(JobFailed, match="over the peer's limit"):
                await queue.run(b"x" * 2000)
            assert await queue.run(b"small") == b"SMALL"
            tasks.cancel_scope.cancel()


async def test_a_worker_for_a_queue_nobody_feeds_waits() -> None:
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [Queue("known")]),
            Dispatch.running(sessions.dialer) as dispatch,
        ):
            with anyio.move_on_after(0.1) as waited:
                await dispatch.work("unknown", echo, 1)
            assert waited.cancelled_caught
            await leave_nothing_behind(sessions)


ROOMY = b"x" * 2000
"""Over `FULL`'s outbox: it waits until every message before it is acked."""
FULL = Settings(outbox=1000)


async def a_worker_that_never_reads(sessions: Sessions, queue: Queue, slots: int) -> tuple[Channel, _Worker]:
    """A worker channel that acks nothing, so the queue's outbox to it stays full; and the queue's view of it."""
    far = await sessions.dialer.open_reserved(label(queue.name))
    await far.send(_encode(Want(slots)))
    while not any(worker.slots for worker in queue._workers):
        await queue._changed.wait()
    return far, next(iter(queue._workers))


async def until_sending(worker: _Worker) -> _Job:
    """The job the queue waits for room to send to *worker*: a send that waits fires nothing to wait on."""
    await anyio.wait_all_tasks_blocked()
    (sending,) = [job for job in worker.jobs.values() if job.state is State.SENDING]
    return sending


async def test_a_job_waiting_for_room_goes_back_to_the_front_when_its_worker_leaves() -> None:
    queue = Queue("jobs")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", FULL) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            far, worker = await a_worker_that_never_reads(sessions, queue, 2)
            ran: list[bytes] = []

            async def recorded(payload: bytes) -> bytes:
                ran.append(payload)
                return payload

            async with anyio.create_task_group() as submitters:
                submitters.start_soon(_lost, queue)
                submitters.start_soon(queue.run, ROOMY)
                assert (await until_sending(worker)).payload == ROOMY
                submitters.start_soon(queue.run, b"behind")
                await anyio.lowlevel.checkpoint()
                far.close()
                tasks.start_soon(dispatch.work, "jobs", recorded, 1)
            assert ran == [ROOMY, b"behind"]
            tasks.cancel_scope.cancel()


async def test_a_job_cancelled_while_it_waits_for_room_ends_when_its_worker_leaves() -> None:
    queue = Queue("jobs")
    ran: list[bytes] = []

    async def recorded(payload: bytes) -> bytes:
        ran.append(payload)
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", FULL) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            far, worker = await a_worker_that_never_reads(sessions, queue, 2)
            async with anyio.create_task_group() as submitters:
                submitters.start_soon(_lost, queue)
                with anyio.CancelScope() as leaving:
                    submitters.start_soon(_cancellable, leaving, queue.run(ROOMY))
                job = await until_sending(worker)
                leaving.cancel()
                await anyio.lowlevel.checkpoint()
                assert job.cancelled
                far.close()
            while queue.workers:
                await queue._changed.wait()
            assert job.state is State.FINISHED
            assert not queue._pending
            tasks.start_soon(dispatch.work, "jobs", recorded, 1)
            assert await queue.run(b"after") == b"after"
            assert ran == [b"after"]
            tasks.cancel_scope.cancel()


async def test_a_job_cancelled_while_it_waits_for_room_is_cancelled_on_the_worker_once_sent() -> None:
    queue = Queue("jobs")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", FULL) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            anyio.create_task_group() as tasks,
        ):
            far, worker = await a_worker_that_never_reads(sessions, queue, 2)
            tasks.start_soon(queue.run, b"held")
            with anyio.CancelScope() as leaving:
                tasks.start_soon(_cancellable, leaving, queue.run(ROOMY))
            job = await until_sending(worker)
            leaving.cancel()
            received = [_to_worker.decode(await far.receive()) for _ in range(3)]
            assert received == [Job(job.number - 1, b"held"), Job(job.number, ROOMY), Cancel(job.number)]
            tasks.cancel_scope.cancel()


@pytest.mark.parametrize("carrier", ["mux-inproc", "calls-udp", "webtransport-udp"])
async def test_one_worker_runs_more_jobs_at_once_than_http3_has_streams(carrier: str) -> None:
    """300 slots are one channel, so one lane, where 300 parked calls would want 300 of aioquic's 128 streams."""
    queue = Queue("jobs")
    started = 0
    every = anyio.Event()

    async def together(payload: bytes) -> bytes:
        nonlocal started
        started += 1
        if started == 300:
            every.set()
        await every.wait()
        return payload

    with anyio.fail_after(20):
        async with (
            a_session_over(carrier) as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(dispatch.work, "jobs", together, 300)
            async with anyio.create_task_group() as submitters:
                for number in range(300):
                    submitters.start_soon(queue.run, b"%d" % (number,))
            tasks.cancel_scope.cancel()


@pytest.mark.parametrize("seed", range(3))
async def test_workers_cut_at_random_run_each_job_at_most_once_and_every_job_ends(seed: int) -> None:
    """A job ends with its result or with `JobLost`; a result means one run, and no job runs twice."""
    rng = random.Random(seed)
    queue = Queue("jobs")
    runs: Counter[bytes] = Counter()

    async def counted(payload: bytes) -> bytes:
        runs[payload] += 1
        await anyio.sleep(rng.random() * 0.005)
        return payload

    outcomes: dict[bytes, str] = {}
    with anyio.fail_after(20):
        async with (
            a_session_over("mux-inproc") as sessions,
            Dispatch.running(sessions.listener, [queue]),
            Dispatch.running(sessions.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):

            async def churn() -> None:
                while True:
                    with anyio.move_on_after(rng.random() * 0.02):
                        await dispatch.work("jobs", counted, rng.randint(1, 4))

            tasks.start_soon(churn)
            tasks.start_soon(churn)

            async def submit(payload: bytes) -> None:
                try:
                    assert await queue.run(payload) == payload
                    outcomes[payload] = "done"
                except JobLost:
                    outcomes[payload] = "lost"

            async with anyio.create_task_group() as submitters:
                for number in range(200):
                    submitters.start_soon(submit, b"%d" % (number,))
            tasks.cancel_scope.cancel()
    assert len(outcomes) == 200
    assert all(count == 1 for count in runs.values())
    assert all(runs[payload] == 1 for payload, outcome in outcomes.items() if outcome == "done")
    assert "lost" in outcomes.values()
