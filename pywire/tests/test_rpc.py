"""What a call promises: one answer or one failure, many at once, and a handler that runs once."""

from __future__ import annotations

from collections.abc import Callable

import anyio
import pytest
from test_session import Sessions, a_session_over

from pywire.rpc import CallFailed, Calls, CallUnanswered, NoSuchMethod
from pywire.session import Session, SessionLost, Settings


async def echo(payload: bytes) -> bytes:
    return payload


async def boom(payload: bytes) -> bytes:
    raise RuntimeError(payload.decode())


async def leave_nothing_behind(sessions: Sessions) -> None:
    for session in (sessions.dialer, sessions.listener):
        await session.wait_idle()
        while session._finished:
            await session._changed.wait()


async def test_answers_come_back_in_the_order_they_are_ready(carrier: str) -> None:
    """The first call answers only once the second call's answer is in: neither holds up the other."""
    second_answered = anyio.Event()

    async def first(payload: bytes) -> bytes:
        await second_answered.wait()
        return b"first " + payload

    async def second(payload: bytes) -> bytes:
        return b"second " + payload

    answers: list[bytes] = []
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Calls.running(sessions.listener, {"first": first, "second": second}),
            Calls.running(sessions.dialer) as calls,
        ):
            async with anyio.create_task_group() as tasks:

                async def call(method: str) -> None:
                    answers.append(await calls.call(method, b"x"))
                    if method == "second":
                        second_answered.set()

                tasks.start_soon(call, "first")
                tasks.start_soon(call, "second")
            assert answers == [b"second x", b"first x"]
            await leave_nothing_behind(sessions)


@pytest.mark.parametrize("carrier", ["mux-inproc", "calls-udp", "webtransport-udp"])
async def test_failures_and_hundreds_of_calls_at_once_leave_nothing_behind(carrier: str) -> None:
    """Over HTTP/3 too, where 300 calls are more lanes than aioquic's 128 streams at once."""
    with anyio.fail_after(10):
        async with (
            a_session_over(carrier) as sessions,
            Calls.running(sessions.listener, {"echo": echo, "boom": boom}),
            Calls.running(sessions.dialer) as calls,
        ):
            async with anyio.create_task_group() as tasks:

                async def call(number: int) -> None:
                    payload = b"%d" % (number,)
                    if number % 3 == 0:
                        assert await calls.call("echo", payload) == payload
                    elif number % 3 == 1:
                        with pytest.raises(CallFailed, match="RuntimeError") as raised:
                            await calls.call("boom", payload)
                        assert not isinstance(raised.value, NoSuchMethod)
                    else:
                        with pytest.raises(NoSuchMethod):
                            await calls.call("nothing", payload)

                for number in range(300):
                    tasks.start_soon(call, number)
            await leave_nothing_behind(sessions)
            assert sessions.dialer.channels == sessions.listener.channels == {}


async def test_a_handler_runs_once_across_a_lost_carrier() -> None:
    runs = 0
    started, release = anyio.Event(), anyio.Event()

    async def slow(payload: bytes) -> bytes:
        nonlocal runs
        runs += 1
        started.set()
        await release.wait()
        return payload

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Calls.running(sessions.listener, {"slow": slow}),
            Calls.running(sessions.dialer) as calls,
        ):
            async with anyio.create_task_group() as tasks:

                async def call() -> None:
                    assert await calls.call("slow", b"x") == b"x"

                tasks.start_soon(call)
                await started.wait()
                await sessions.cut()
                await sessions.dialer.wait_for_carrier(2)
                release.set()
            assert runs == 1
            await leave_nothing_behind(sessions)


async def test_a_lost_session_fails_the_call_and_cancels_its_handler() -> None:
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
            Calls.running(sessions.listener, {"parked": parked}),
            Calls.running(sessions.dialer) as calls,
        ):
            async with anyio.create_task_group() as tasks:

                async def call() -> None:
                    with pytest.raises(SessionLost):
                        await calls.call("parked", b"x")

                tasks.start_soon(call)
                await started.wait()
                await close(sessions.dialer)
            await cancelled.wait()


async def close(session: Session) -> None:
    """What leaving `Session.dialing` does."""
    await session._say_bye()
    session._fail(SessionLost("the session closed"))


async def test_a_cancelled_call_cancels_its_handler() -> None:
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
            Calls.running(sessions.listener, {"parked": parked}),
            Calls.running(sessions.dialer) as calls,
        ):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(calls.call, "parked", b"x")
                await started.wait()
                tasks.cancel_scope.cancel()
            await cancelled.wait()
            await leave_nothing_behind(sessions)


async def test_a_server_that_stops_answering_ends_a_running_call_unanswered() -> None:
    started = anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        await anyio.sleep_forever()
        return payload

    with anyio.fail_after(10):
        async with a_session_over("mux-inproc") as sessions, Calls.running(sessions.dialer) as calls:
            async with anyio.create_task_group() as tasks:
                stop = anyio.Event()

                async def serve() -> None:
                    async with Calls.running(sessions.listener, {"parked": parked}):
                        await stop.wait()

                tasks.start_soon(serve)
                async with anyio.create_task_group() as callers:

                    async def caller() -> None:
                        with pytest.raises(CallUnanswered):
                            await calls.call("parked", b"x")

                    callers.start_soon(caller)
                    await started.wait()
                    stop.set()
            # The session reads each answer's channel to its end, with no `Calls` left there.
            await leave_nothing_behind(sessions)


async def test_a_call_whose_own_side_stops_calling_ends_unanswered() -> None:
    started = anyio.Event()

    async def parked(payload: bytes) -> bytes:
        started.set()
        await anyio.sleep_forever()
        return payload

    with anyio.fail_after(10):
        async with a_session_over("mux-inproc") as sessions, Calls.running(sessions.listener, {"parked": parked}):
            stop = anyio.Event()
            ended: list[BaseException] = []
            async with anyio.create_task_group() as tasks:

                async def call_until_stopped() -> None:
                    async with Calls.running(sessions.dialer) as calls:
                        tasks.start_soon(caller, calls)
                        await stop.wait()

                async def caller(calls: Calls) -> None:
                    try:
                        await calls.call("parked", b"x")
                    except CallUnanswered as unanswered:
                        ended.append(unanswered)
                    with pytest.raises(CallUnanswered, match="calls stopped here"):
                        await calls.call("parked", b"y")

                tasks.start_soon(call_until_stopped)
                await started.wait()
                stop.set()
            assert [str(each) for each in ended] == ["parked: calls stopped here"]
            # The session reads the stopped call's channel to its end, with no `Calls` left here.
            await leave_nothing_behind(sessions)


async def test_parked_calls_take_jobs_and_a_cancelled_one_takes_none() -> None:
    """Work stealing: a worker's call waits for a job, and one it gave up on is never answered."""
    parked, cancelled, jobs_count = 20, 10, 10
    jobs_in, jobs_out = anyio.create_memory_object_stream[bytes](jobs_count)
    waiting = 0
    given_up = 0
    changed = anyio.Event()

    async def next_job(_payload: bytes) -> bytes:
        nonlocal waiting, given_up, changed
        waiting += 1
        changed.set()
        try:
            return await jobs_out.receive()
        except anyio.get_cancelled_exc_class():
            given_up += 1
            changed.set()
            raise

    async def until(condition: Callable[[], bool]) -> None:
        nonlocal changed
        while not condition():
            await changed.wait()
            changed = anyio.Event()

    got: list[bytes] = []
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Calls.running(sessions.listener, {"next": next_job}),
            Calls.running(sessions.dialer) as calls,
        ):
            dropped = [anyio.CancelScope() for _ in range(cancelled)]
            async with anyio.create_task_group() as tasks:

                async def worker(scope: anyio.CancelScope) -> None:
                    with scope:
                        got.append(await calls.call("next", b""))

                for number in range(parked):
                    tasks.start_soon(worker, dropped[number] if number < cancelled else anyio.CancelScope())
                await until(lambda: waiting == parked)
                for scope in dropped:
                    scope.cancel()
                await until(lambda: given_up == cancelled)
                for number in range(jobs_count):
                    await jobs_in.send(b"job %d" % (number,))
            assert sorted(got) == sorted(b"job %d" % (number,) for number in range(jobs_count))
            await leave_nothing_behind(sessions)


async def test_an_answer_over_the_message_limit_fails_that_call_alone() -> None:
    async def big(payload: bytes) -> bytes:
        return payload * 2000

    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc", Settings(message_limit=1000)) as sessions,
            Calls.running(sessions.listener, {"big": big, "echo": echo}),
            Calls.running(sessions.dialer) as calls,
        ):
            with pytest.raises(CallFailed, match="over the message limit"):
                await calls.call("big", b"x")
            assert await calls.call("echo", b"x") == b"x"


async def test_either_side_calls_and_a_call_never_comes_out_of_accept() -> None:
    with anyio.fail_after(10):
        async with (
            a_session_over("mux-inproc") as sessions,
            Calls.running(sessions.listener, {"echo": echo}) as listener_calls,
            Calls.running(sessions.dialer, {"echo": echo}) as calls,
        ):
            assert await calls.call("echo", b"x") == b"x"
            assert await listener_calls.call("echo", b"y") == b"y"
            plain = await sessions.dialer.open("plain")
            assert (await sessions.listener.accept()).label == "plain"
            await plain.aclose()
            with pytest.raises(ValueError, match="pywire's own"):
                await sessions.dialer.open("~mine")
