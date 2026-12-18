"""What push promises: a pool spreads jobs by load, a worker runs at most its slots, and a lost job says so."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
from test_dispatch import _raises_session_lost
from test_rpc import close
from test_session import a_session_over

from tether.dispatch import Dispatch, Handler, JobFailed, JobLost, Queue
from tether.push import LOADS, Offer, Pool
from tether.rpc import Calls
from tether.session import Session
from tether.topics import KeyedTopic, Topics


@asynccontextmanager
async def serving(session: Session, offer: Offer) -> AsyncIterator[None]:
    async with Topics.running(session, [offer.loads]), Calls.running(session, {offer.name: offer.handle}):
        yield


@asynccontextmanager
async def pushing(session: Session, pool: Pool) -> AsyncIterator[None]:
    async with Topics.running(session) as topics, Calls.running(session) as calls, pool.joined(calls, topics):
        yield


async def until_workers(pool: Pool, count: int) -> None:
    while pool.workers != count:
        await pool._changed.wait()


class Counted:
    """A handler that counts the jobs it runs at once, and parks those that ask."""

    def __init__(self, name: str, ran: list[str] | None = None) -> None:
        self.name = name
        self.ran = ran if ran is not None else []
        self.running = 0
        self.most = 0
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.cancelled = anyio.Event()

    async def __call__(self, payload: bytes) -> bytes:
        self.ran.append(self.name)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if payload == b"park":
                self.started.set()
                await self.release.wait()
            elif payload == b"bad":
                raise ValueError("no")
            else:
                await anyio.sleep(0.005)
            return payload.upper()
        except anyio.get_cancelled_exc_class():
            self.cancelled.set()
            raise
        finally:
            self.running -= 1


def offer(handler: Handler, slots: int) -> Offer:
    return Offer(KeyedTopic(LOADS), "builds", handler, slots)


async def test_a_pool_runs_each_job_on_a_worker_and_gets_its_answer(carrier: str) -> None:
    pool = Pool("builds")
    worker = Counted("only")
    results: dict[int, bytes] = {}
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            serving(sessions.listener, offer(worker, 2)),
            pushing(sessions.dialer, pool),
        ):
            await until_workers(pool, 1)

            async def submit(number: int) -> None:
                results[number] = await pool.run(b"job %d" % (number,))

            async with anyio.create_task_group() as submitters:
                for number in range(20):
                    submitters.start_soon(submit, number)
    assert results == {number: b"JOB %d" % (number,) for number in range(20)}
    assert worker.most == 2


async def test_a_burst_spreads_over_the_workers_and_none_runs_more_than_its_slots() -> None:
    pool = Pool("builds")
    ran: list[str] = []
    first, second = Counted("first", ran), Counted("second", ran)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as one,
            a_session_over("mux-inproc") as two,
            serving(one.listener, offer(first, 1)),
            serving(two.listener, offer(second, 5)),
            pushing(one.dialer, pool),
            pushing(two.dialer, pool),
        ):
            await until_workers(pool, 2)
            async with anyio.create_task_group() as submitters:
                for number in range(6):
                    submitters.start_soon(pool.run, b"%d" % (number,))
    # The six picks come before any load moves: only the pool's own count spreads them.
    assert Counter(ran) == {"first": 1, "second": 5}
    assert (first.most, second.most) == (1, 5)


async def test_equal_workers_take_turns() -> None:
    pool = Pool("builds")
    ran: list[str] = []
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as one,
            a_session_over("mux-inproc") as two,
            serving(one.listener, offer(Counted("first", ran), 4)),
            serving(two.listener, offer(Counted("second", ran), 4)),
            pushing(one.dialer, pool),
            pushing(two.dialer, pool),
        ):
            await until_workers(pool, 2)
            for number in range(6):
                await pool.run(b"%d" % (number,))
    assert ran in (["first", "second"] * 3, ["second", "first"] * 3)


async def test_a_job_waits_while_every_worker_is_full_and_a_freed_slot_takes_it() -> None:
    pool = Pool("builds")
    worker = Counted("only")
    served = offer(worker, 1)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            serving(sessions.listener, served),
            pushing(sessions.dialer, pool),
            anyio.create_task_group() as tasks,
        ):
            await until_workers(pool, 1)
            tasks.start_soon(pool.run, b"park")
            await worker.started.wait()
            second = anyio.Event()

            async def submit() -> None:
                assert await pool.run(b"next") == b"NEXT"
                second.set()

            tasks.start_soon(submit)
            await anyio.sleep(0.05)
            assert served.taken == 1
            worker.release.set()
            await second.wait()
    assert worker.ran == ["only", "only"]


async def test_two_pools_on_one_worker_never_run_more_than_its_slots() -> None:
    worker = Counted("only")
    served = offer(worker, 2)
    pools = [Pool("builds"), Pool("builds")]
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as one,
            a_session_over("mux-inproc") as two,
            serving(one.listener, served),
            serving(two.listener, served),
            pushing(one.dialer, pools[0]),
            pushing(two.dialer, pools[1]),
        ):
            await until_workers(pools[0], 1)
            await until_workers(pools[1], 1)
            async with anyio.create_task_group() as submitters:
                for number in range(20):
                    submitters.start_soon(pools[number % 2].run, b"%d" % (number,))
    assert worker.most == 2
    assert len(worker.ran) == 20


async def test_a_handler_that_raises_fails_the_job_and_frees_the_slot() -> None:
    pool = Pool("builds")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            serving(sessions.listener, offer(Counted("only"), 1)),
            pushing(sessions.dialer, pool),
        ):
            await until_workers(pool, 1)
            with pytest.raises(JobFailed, match="no"):
                await pool.run(b"bad")
            assert await pool.run(b"good") == b"GOOD"


async def test_a_caller_that_leaves_cancels_the_handler_and_frees_the_slot() -> None:
    pool = Pool("builds")
    worker = Counted("only")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            serving(sessions.listener, offer(worker, 1)),
            pushing(sessions.dialer, pool),
        ):
            await until_workers(pool, 1)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(pool.run, b"park")
                await worker.started.wait()
                tasks.cancel_scope.cancel()
            await worker.cancelled.wait()
            assert await pool.run(b"next") == b"NEXT"


async def test_a_lost_session_loses_its_job_and_the_next_goes_to_another_worker() -> None:
    pool = Pool("builds")
    ran: list[str] = []
    first, second = Counted("first", ran), Counted("second", ran)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as one,
            a_session_over("mux-inproc") as two,
            serving(one.listener, offer(first, 2)),
            serving(two.listener, offer(second, 1)),
            pushing(one.dialer, pool),
            pushing(two.dialer, pool),
        ):
            await until_workers(pool, 2)

            async def submit() -> None:
                with pytest.raises(JobLost):
                    await pool.run(b"park")

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(submit)
                await first.started.wait()
                await close(one.dialer)
            await until_workers(pool, 1)
            assert await pool.run(b"next") == b"NEXT"
            first.release.set()
    assert ran == ["first", "second"]


async def test_a_worker_that_stops_serving_while_it_holds_a_job_loses_it() -> None:
    pool = Pool("builds")
    worker = Counted("only")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            pushing(sessions.dialer, pool),
            anyio.create_task_group() as tasks,
        ):
            stop = anyio.Event()

            async def serve() -> None:
                async with serving(sessions.listener, offer(worker, 1)):
                    await stop.wait()

            tasks.start_soon(serve)
            await until_workers(pool, 1)

            async def submit() -> None:
                with pytest.raises(JobLost):
                    await pool.run(b"park")

            async with anyio.create_task_group() as submitters:
                submitters.start_soon(submit)
                await worker.started.wait()
                stop.set()
            await worker.cancelled.wait()


async def test_a_job_sent_after_the_worker_stopped_answering_is_lost_when_its_load_ends() -> None:
    pool = Pool("builds")
    worker = Counted("only")
    served = offer(worker, 1)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            pushing(sessions.dialer, pool),
            anyio.create_task_group() as tasks,
        ):
            calls_gone, topics_gone = anyio.Event(), anyio.Event()
            stop_calls, stop_topics = anyio.Event(), anyio.Event()

            async def serve() -> None:
                async with Topics.running(sessions.listener, [served.loads]):
                    async with Calls.running(sessions.listener, {served.name: served.handle}):
                        await stop_calls.wait()
                    calls_gone.set()
                    await stop_topics.wait()
                topics_gone.set()

            tasks.start_soon(serve)
            await until_workers(pool, 1)
            stop_calls.set()
            await calls_gone.wait()
            lost = anyio.Event()

            async def submit() -> None:
                with pytest.raises(JobLost, match="stopped publishing"):
                    await pool.run(b"x")
                lost.set()

            tasks.start_soon(submit)
            await anyio.sleep(0.05)
            assert not lost.is_set()
            stop_topics.set()
            await lost.wait()
    assert worker.ran == []


async def test_a_job_lost_below_a_push_node_is_lost_at_the_top() -> None:
    top = Pool("builds")
    queue = Queue("builds")
    leaf = Counted("leaf")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as upper,
            a_session_over("mux-inproc") as lower,
            serving(upper.listener, offer(queue.run, 1)),
            pushing(upper.dialer, top),
            Dispatch.running(lower.listener, [queue]),
            Dispatch.running(lower.dialer) as dispatch,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(_raises_session_lost, dispatch.work("builds", leaf, 1))
            await until_workers(top, 1)

            async def submit() -> None:
                with pytest.raises(JobLost):
                    await top.run(b"park")

            async with anyio.create_task_group() as submitters:
                submitters.start_soon(submit)
                await leaf.started.wait()
                await close(lower.dialer)


async def test_a_job_lost_below_a_pull_worker_that_pushes_is_lost_at_the_queue() -> None:
    queue = Queue("builds")
    below = Pool("builds")
    leaf = Counted("leaf")
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as upper,
            a_session_over("mux-inproc") as lower,
            Dispatch.running(upper.listener, [queue]),
            Dispatch.running(upper.dialer) as dispatch,
            serving(lower.listener, offer(leaf, 1)),
            pushing(lower.dialer, below),
            anyio.create_task_group() as tasks,
        ):
            await until_workers(below, 1)
            stop = anyio.Event()
            tasks.start_soon(dispatch.work, "builds", below.run, 1, stop)

            async def submit() -> None:
                with pytest.raises(JobLost):
                    await queue.run(b"park")

            async with anyio.create_task_group() as submitters:
                submitters.start_soon(submit)
                await leaf.started.wait()
                await close(lower.dialer)
            stop.set()


async def test_a_withdrawn_offer_takes_no_new_job_and_finishes_the_one_it_holds() -> None:
    pool = Pool("builds")
    ran: list[str] = []
    first, second = Counted("first", ran), Counted("second", ran)
    withdrawn = offer(first, 3)
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as one,
            a_session_over("mux-inproc") as two,
            serving(one.listener, withdrawn),
            serving(two.listener, offer(second, 1)),
            pushing(one.dialer, pool),
            pushing(two.dialer, pool),
            anyio.create_task_group() as tasks,
        ):
            await until_workers(pool, 2)
            held = anyio.Event()

            async def hold() -> None:
                assert await pool.run(b"park") == b"PARK"
                held.set()

            tasks.start_soon(hold)
            await first.started.wait()
            await withdrawn.withdraw()
            await until_workers(pool, 1)
            for number in range(4):
                await pool.run(b"%d" % (number,))
            first.release.set()
            await held.wait()
    assert ran == ["first"] + ["second"] * 4
