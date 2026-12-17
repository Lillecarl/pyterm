"""Calls over a session: a request, and one answer, on a channel of its own.

A call is an ordered channel labelled `CALLS`. The caller sends a `Request`,
the server sends a `Returned` or a `Failed`, and each side then sends `End`.
The caller's `End` before an answer cancels the call, and the server cancels
the handler. Many calls run at once, and a slow answer holds up no other.

A lost carrier costs a call nothing: the session resends below it, so each
handler runs once. A lost session fails the call with `SessionLost`. The
caller then cannot know whether the handler ran, and pywire never runs it
again.

Each side that answers calls runs `Calls.running`. A call to a peer that
runs none waits until the caller cancels it or the session is lost. A
call still waiting when its own side's `Calls.running` ends fails with
`CallUnanswered`.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from enum import StrEnum

import anyio
import anyio.abc
import msgspec

from pywire.session import ENVELOPE, RESERVED, Channel, Session, SessionLost

CALLS = RESERVED + "call"
"""The label of a call's channel."""


class Request(msgspec.Struct, frozen=True, tag="request"):
    method: str
    payload: bytes


class Returned(msgspec.Struct, frozen=True, tag="returned"):
    payload: bytes


class Failure(StrEnum):
    RAISED = "raised"
    """The handler raised, or the request did not decode."""
    UNKNOWN = "unknown"
    """The server has no handler for the method."""


class Failed(msgspec.Struct, frozen=True, tag="failed"):
    failure: Failure
    message: str


type Answer = Returned | Failed

_encode = msgspec.msgpack.Encoder().encode
_requests = msgspec.msgpack.Decoder(Request)
_answers = msgspec.msgpack.Decoder(Answer)

Handler = Callable[[bytes], Awaitable[bytes]]
"""Answers one call: takes the request's payload, returns the answer's."""


class CallFailed(Exception):
    """The peer answered the call with a failure: its handler raised, or it ended the call unanswered."""

    def __init__(self, method: str, message: str) -> None:
        super().__init__("%s: %s" % (method, message))
        self.method = method
        self.message = message


class NoSuchMethod(CallFailed):
    """The peer has no handler for the method."""


class CallUnanswered(CallFailed):
    """The peer ended the call with no answer, as it does when it stops answering calls: the handler may have run."""


class Calls:
    """Makes calls over a session, and answers the peer's calls with *handlers*, by method name."""

    def __init__(self, session: Session, handlers: Mapping[str, Handler], tasks: anyio.abc.TaskGroup) -> None:
        self.session = session
        self.handlers = dict(handlers)
        self._tasks = tasks
        self._stopped = False
        #: The calls made here that wait for an answer.
        self._waiting: set[anyio.CancelScope] = set()

    @classmethod
    @asynccontextmanager
    async def running(cls, session: Session, handlers: Mapping[str, Handler] | None = None) -> AsyncIterator[Calls]:
        """Answer calls for the life of the block. On exit, calls still running here are cancelled."""
        async with anyio.create_task_group() as tasks:
            calls = cls(session, handlers or {}, tasks)
            tasks.start_soon(calls._serve)
            try:
                yield calls
            finally:
                calls._stopped = True
                for waiting in calls._waiting:
                    waiting.cancel()
                tasks.cancel_scope.cancel()

    async def call(self, method: str, payload: bytes) -> bytes:
        """The answer of the peer's handler for *method*.

        `CallFailed` if the handler raised, `NoSuchMethod` if the peer has none,
        `CallUnanswered` if the peer ended the call first or `running` ended here,
        `SessionLost` if the session went first.
        """
        if self._stopped:
            raise CallUnanswered(method, "calls stopped here")
        answer: Answer | None = None
        with anyio.CancelScope() as waiting:
            self._waiting.add(waiting)
            channel = None
            try:
                channel = await self.session.open_reserved(CALLS)
                await channel.send(_encode(Request(method, payload)))
                answer = _answers.decode(await channel.receive())
            except anyio.EndOfStream:
                raise CallUnanswered(method, "the peer ended the call unanswered") from None
            finally:
                self._waiting.discard(waiting)
                if channel is not None:
                    channel.close()
                    # Once `running` ended its tasks are gone: the session forgets the channel when it ends.
                    if not self._stopped:
                        self._tasks.start_soon(_drain, channel)
        if answer is None:
            raise CallUnanswered(method, "calls stopped here")
        if isinstance(answer, Failed):
            raise (NoSuchMethod if answer.failure is Failure.UNKNOWN else CallFailed)(method, answer.message)
        return answer.payload

    async def _serve(self) -> None:
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while True:
                channel = await self.session.accept_reserved(CALLS)
                if isinstance(channel, Channel):
                    self._tasks.start_soon(self._answer, channel)

    async def _answer(self, channel: Channel) -> None:
        """Run the handler for the call on *channel*, until it returns or the caller cancels it."""
        with contextlib.suppress(SessionLost):
            try:
                try:
                    request = await channel.receive()
                except anyio.EndOfStream:
                    return
                async with anyio.create_task_group() as tasks:
                    handling = anyio.CancelScope()
                    tasks.start_soon(_watch, channel, handling)
                    answer: Answer | None = None
                    with handling:
                        answer = await self._run(request)
                    if answer is not None:
                        encoded = _encode(answer)
                        if len(encoded) + ENVELOPE > self.session.settings.message_limit:
                            too_big = "an answer of %d bytes, over the message limit" % (len(encoded),)
                            encoded = _encode(Failed(Failure.RAISED, too_big))
                        await channel.send(encoded)
            finally:
                channel.close()

    async def _run(self, encoded: bytes) -> Answer:
        try:
            request = _requests.decode(encoded)
        except msgspec.DecodeError as error:
            return Failed(Failure.RAISED, "a request that does not decode: %s" % (error,))
        handler = self.handlers.get(request.method)
        if handler is None:
            return Failed(Failure.UNKNOWN, "no handler for %r" % (request.method,))
        try:
            return Returned(await handler(request.payload))
        except Exception as error:
            return Failed(Failure.RAISED, repr(error))


async def _watch(channel: Channel, handling: anyio.CancelScope) -> None:
    """Read *channel* to its `End`, and cancel *handling* then: a caller that ends first cancelled the call."""
    with contextlib.suppress(anyio.EndOfStream):
        while True:
            await channel.receive()
    handling.cancel()


async def _drain(channel: Channel) -> None:
    """Read *channel* to the peer's `End`, so the session can forget it."""
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel.receive()
