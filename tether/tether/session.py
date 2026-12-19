"""Channels that outlive the carrier under them.

A session runs over one carrier at a time. When the carrier goes, the dialer
makes a new one and the session resumes on it: each side says, per channel,
the number of the next message it wants, and the other resends from there
out of its outbox. An ordered channel delivers each message once and in
order, across any number of lost carriers. A keyed or a lossy channel leaves
out what its `Kind` lets it, and the receiver accepts the gap.

On each carrier the dialer first opens a control lane and sends `Hello`; the
listener answers with its own. Acks travel on the control lane, never behind
data a peer is not reading. So do `Forgot` for a channel done with, `Took`
for a lane the peer opened and this side took, `Ping`
when a heartbeat passed with nothing else to say, the dialer's `Bye`, and
the listener's `Away` before a handover.

Each channel has a lane of its own, which starts with `Attach` and then
carries numbered `Data`, or `Put` on a keyed channel, and one `End`. Only the side that opened a channel
attaches it again on a new carrier.

A label that starts with `RESERVED` belongs to one of tether's patterns, such
as `tether.rpc`: its channels come out of `Session.accept_reserved`, never
out of `Session.accept`.
"""

from __future__ import annotations

import contextlib
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import ClassVar, NamedTuple, cast

import anyio
import anyio.abc
import anyio.lowlevel
import msgspec
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

from tether.carrier import Arrivals, Carrier, Lane
from tether.framing import FramingError, frame, read_message
from tether.mux import SESSION_HEADER, Headers
from tether.signal import Signal

RESERVED = "~"
"""Labels that start with this belong to tether: `Session.accept` never returns their channels."""

CONTROL = RESERVED + "control"
"""The label of a carrier's control lane."""

Redial = Callable[[str], AbstractAsyncContextManager[Carrier]]
"""Opens one carrier for the session named by its argument. See `affinity`.

Any error it raises is one failed attempt, and the session tries again,
except `SessionLost`: that says the peer is gone for good, and the session
ends with it at once.
"""


def affinity(session: str) -> Headers:
    """Headers that name *session*: give them to a carrier that crosses a balancer.

    A balancer that hashes on `SESSION_HEADER` sends every carrier of a session
    to the one backend that holds it. Without that, a redial may reach a backend
    that does not know the session, and the session is lost.
    """
    return [(SESSION_HEADER, session.encode())]


class Hello(msgspec.Struct, frozen=True, tag="hello"):
    session: str
    wanted: dict[str, int]
    """Per channel this side knows, the number of the next message it wants."""
    heartbeat: float
    """This side's `Settings.heartbeat`: the peer's silence timeout scales to it."""
    finished: list[str] = []
    """Channels this side has done with: both `End`s went through."""
    resumed: bool = False
    """In the listener's answer: it knew the session already."""
    linger: float | None = None
    """This side's `Settings.linger`. A listener waits for a dialer that went away for this long, at most its own."""
    replaces: str | None = None
    """A session this dialer gave up on: the listener ends it at once, rather than wait out its linger."""


class Ack(msgspec.Struct, frozen=True, tag="ack"):
    channel: str
    wanted: int


class Forgot(msgspec.Struct, frozen=True, tag="forgot"):
    """This side is done with a channel: the peer need not keep refusing it."""

    channel: str


class Took(msgspec.Struct, frozen=True, tag="took"):
    """This side took the lane the peer opened for a channel: see `Settings.attaching`."""

    channel: str


class Ping(msgspec.Struct, frozen=True, tag="ping"):
    """Sent on a control lane that had nothing else to carry for a heartbeat."""


class Bye(msgspec.Struct, frozen=True, tag="bye"):
    """The dialer closed the session: the listener need not wait for it to come back."""


class Away(msgspec.Struct, frozen=True, tag="away"):
    """The listener hands the session to a successor: the dialer waits for its next carrier this long, past its linger."""

    seconds: float


class Kind(StrEnum):
    """What a channel does when its peer is slow. Both directions of a channel share it."""

    ORDERED = "ordered"
    """Every message arrives, in order: a full outbox makes `send` wait."""
    KEYED = "keyed"
    """The newest value per key: a new value takes the place of the unacked one."""
    LOSSY = "lossy"
    """The newest messages: a full outbox drops its oldest unsent message."""


class Attach(msgspec.Struct, frozen=True, tag="attach"):
    channel: str
    label: str
    kind: Kind = Kind.ORDERED


class Data(msgspec.Struct, frozen=True, tag="data"):
    number: int
    payload: bytes


class Put(msgspec.Struct, frozen=True, tag="put"):
    """A keyed channel's value for *key*; None says the key is gone."""

    number: int
    key: str
    payload: bytes | None


class End(msgspec.Struct, frozen=True, tag="end"):
    number: int


HANDOVER_VERSION = 1


class FrozenEntry(msgspec.Struct, frozen=True):
    number: int
    encoded: bytes
    key: str | None
    final: bool


class FrozenChannel(msgspec.Struct, frozen=True):
    key: str
    label: str
    kind: Kind
    opener: bool
    accepted: bool
    wanted: int
    missed: int
    ending: bool
    ended: bool
    limit: int
    low: int
    next_number: int
    dropped: int
    entries: list[FrozenEntry]


class FrozenSession(msgspec.Struct, frozen=True):
    ident: str
    accepted: bool
    opened: int
    carriers: int
    finished: list[str]
    channels: list[FrozenChannel]
    peer_linger: float | None = None


class Handover(msgspec.Struct, frozen=True):
    """What `SessionServer.hand_over` gives its successor.

    Old code writes it and new code reads it, so it is the one tether format
    that two versions exchange. A change to it takes a new `version`, and the
    reader of the new version still reads each older one.
    """

    version: int
    sessions: list[FrozenSession]


type ControlMessage = Hello | Ack | Forgot | Took | Ping | Bye | Away
type LaneMessage = Attach | Data | Put | End

_encode = msgspec.msgpack.Encoder().encode
_control = msgspec.msgpack.Decoder(ControlMessage)
_lane = msgspec.msgpack.Decoder(LaneMessage)
_handover = msgspec.msgpack.Decoder(Handover)

ENVELOPE = 64
"""Bytes a `Data` message may add around its payload: tag, number and lengths."""

BYE_TIMEOUT = 1.0
"""Seconds a closing dialer gives its `Bye` to reach the carrier."""

CARRIER_ERRORS = (
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
    anyio.IncompleteRead,
    FramingError,
    msgspec.DecodeError,
    OSError,
    TimeoutError,
)
"""What ends one carrier's run. The session goes on over the next one."""


class SessionLost(Exception):
    """The session ended: it closed, the peer forgot it, or no carrier came back in time."""


class HandedOver(SessionLost):
    """The server handed the session to a successor, which serves it on: see `SessionServer.hand_over`."""


@dataclass(frozen=True, slots=True)
class Settings:
    outbox: int = 1 << 20
    """Bytes a channel holds that the peer has not acked. A send waits for room."""
    message_limit: int = 16 << 20
    attaching: int = 32
    """Lanes this side opens that the peer has not yet taken, at most.

    Keep it under the peer carrier's `pending_opens`: a carrier refuses lanes
    past that, and a refused lane costs the whole carrier.
    """
    hello_timeout: float = 10.0
    redial_delay: float = 0.05
    """The first wait before a redial; it doubles up to `redial_delay_max`."""
    redial_delay_max: float = 2.0
    linger: float = 30.0
    """Seconds the dialer goes on redialing, and the listener waits for it, before the session is lost.

    The dialer names its own in `Hello`, and the listener waits the shorter of the two.
    """
    ack_delay: float = 0.005
    """Seconds an ack waits for more to join it, unless a quarter of `outbox` bytes are read and unacked.

    An ack written at once runs in the same loop turns as the work the message
    started: over pymux, a keystroke reaches its pane about 0.15 ms later.
    The cost of waiting: the sender's outbox, and `Channel.delivered`, learn
    of what was read up to this much later.
    """
    handover_wait: float = 60.0
    """Seconds `SessionServer.announce_handover` asks each dialer to wait for the successor, past its linger.

    A successor can take long to start: a new build on a cold store or a loaded machine.
    """
    heartbeat: float = 5.0
    """Seconds of silence on the control lane after which a side sends `Ping`."""
    heartbeat_timeout: float = 20.0
    """Seconds without a word from the peer after which a carrier counts as lost.

    A peer with a longer heartbeat gets a timeout in the same proportion to its own.

    A carrier can die without an error: a NAT drops its mapping, or a host
    vanishes. Then nothing fails a read, and only this notices.
    """

    def __post_init__(self) -> None:
        if self.heartbeat_timeout <= self.heartbeat:
            raise ValueError("heartbeat_timeout %g is not over heartbeat %g" % (self.heartbeat_timeout, self.heartbeat))


@dataclass(slots=True)
class Entry:
    number: int
    encoded: bytes
    key: str | None = None
    final: bool = False
    """The channel's `End`: every kind keeps it until acked."""


@dataclass
class Outbox:
    """What an ordered channel sent and the peer has not acked, by number."""

    limit: int
    entries: dict[int, Entry] = field(default_factory=dict)
    next_number: int = 0
    size: int = 0
    low: int = 0
    """No entry is below this number."""

    def has_room(self, size: int) -> bool:
        return not self.entries or self.size + size <= self.limit

    def push(self, message: Data | Put | End, key: str | None = None) -> None:
        encoded = frame(_encode(message))
        self.entries[self.next_number] = Entry(self.next_number, encoded, key, isinstance(message, End))
        self.next_number += 1
        self.size += len(encoded)

    def acked(self, wanted: int) -> bool:
        """Drop everything below *wanted*. True when something went."""
        dropped = False
        while self.low < min(wanted, self.next_number):
            dropped |= self._remove(self.low) is not None
            self.low += 1
        return dropped

    def next_from(self, number: int) -> Entry | None:
        """The first entry at *number* or above."""
        for at in range(max(number, self.low), self.next_number):
            entry = self.entries.get(at)
            if entry is not None:
                return entry
        return None

    def written(self, entry: Entry) -> None:
        """*entry* went out on a lane."""

    def _remove(self, number: int) -> Entry | None:
        entry = self.entries.pop(number, None)
        if entry is not None:
            self.size -= len(entry.encoded)
        return entry

    def _freeze(self) -> list[FrozenEntry]:
        return [FrozenEntry(entry.number, entry.encoded, entry.key, entry.final) for entry in self.entries.values()]

    def _thaw(self, frozen: FrozenChannel) -> None:
        self.low, self.next_number = frozen.low, frozen.next_number
        for entry in frozen.entries:
            self.entries[entry.number] = Entry(entry.number, entry.encoded, entry.key, entry.final)
            self.size += len(entry.encoded)


@dataclass
class KeyedOutbox(Outbox):
    """The newest unacked value per key. It never fills: it holds one entry per key."""

    latest: dict[str, int] = field(default_factory=dict)

    def _thaw(self, frozen: FrozenChannel) -> None:
        super()._thaw(frozen)
        self.latest = {entry.key: entry.number for entry in frozen.entries if entry.key is not None}

    def has_room(self, size: int) -> bool:
        return True

    def push(self, message: Data | Put | End, key: str | None = None) -> None:
        if key is not None and key in self.latest:
            self._remove(self.latest[key])
        super().push(message, key)
        if key is not None:
            self.latest[key] = self.next_number - 1

    def _remove(self, number: int) -> Entry | None:
        entry = super()._remove(number)
        if entry is not None and entry.key is not None and self.latest.get(entry.key) == number:
            del self.latest[entry.key]
        return entry


@dataclass
class LossyOutbox(Outbox):
    """Messages not yet written, the newest that fit in `limit`. A written message is gone."""

    dropped: int = 0
    """Messages that left unwritten, to make room for newer ones."""

    def has_room(self, size: int) -> bool:
        return True

    def push(self, message: Data | Put | End, key: str | None = None) -> None:
        if not isinstance(message, End):
            incoming = len(frame(_encode(message)))
            while self.entries and self.size + incoming > self.limit:
                oldest = next(iter(self.entries.values()))
                if oldest.final:
                    break
                self._remove(oldest.number)
                self.dropped += 1
        super().push(message, key)

    def written(self, entry: Entry) -> None:
        if not entry.final and self._remove(entry.number) is None:
            # Dropped while the lane was writing it: it went out after all.
            self.dropped -= 1

    def _thaw(self, frozen: FrozenChannel) -> None:
        super()._thaw(frozen)
        self.dropped = frozen.dropped


class Update(NamedTuple):
    """What a keyed channel receives: the newest value of *key*, or None once the key is gone."""

    key: str
    value: bytes | None


class ChannelBase:
    """What every kind of channel shares: numbered messages, acks, resends and `End`.

    One task per carrier writes the outbox to the lane, so a cancelled send
    never leaves half a message on it.
    """

    kind: ClassVar[Kind]
    _outbox: ClassVar[type[Outbox]]
    _carries: ClassVar[type[Data | Put]]
    _gaps: ClassVar[bool]
    """Numbers may skip: the sender left messages out on purpose."""

    def __init__(self, session: Session, key: str, label: str, *, opener: bool, limit: int | None = None) -> None:
        self.session = session
        self.key = key
        self.label = label
        self.opener = opener
        self.accepted = opener
        """The application holds it: it opened it, or `accept` returned it."""
        self._offered = False
        """It waits in an accept queue, or a send to one is under way."""
        self.outbox = self._outbox(session.settings.outbox if limit is None else limit)
        self.wanted = 0
        """The number of the next message this side wants."""
        self.missed = 0
        """Messages the peer sent that never arrived here: only a channel whose kind allows gaps misses any."""
        self._sent = 0
        """The number of the next message to write on the current lane."""
        self._ending = False
        self._ended = False
        self._done = False
        self._lane: Lane | None = None
        self._reader: BufferedByteReceiveStream | None = None
        self._changed = Signal()
        self._reading = anyio.Lock()

    def __repr__(self) -> str:
        return "<%s %s %r>" % (type(self).__name__, self.key, self.label)

    def _check_send(self, size: int) -> None:
        if self._ending:
            raise anyio.ClosedResourceError
        if size + ENVELOPE > self.session.settings.message_limit:
            raise ValueError("a message of %d bytes, over the peer's limit" % (size,))

    async def _next(self) -> Data | Put:
        """The next message. `EndOfStream` once the peer's `End` arrived."""
        async with self._reading:
            while True:
                self.session._check()
                if self._ended:
                    raise anyio.EndOfStream
                reader = self._reader
                if reader is None:
                    await self._changed.wait()
                    continue
                try:
                    encoded = await read_message(reader, self.session.settings.message_limit)
                    message = _lane.decode(encoded)
                    if not isinstance(message, (self._carries, End)) or (
                        message.number > self.wanted and not self._gaps
                    ):
                        raise FramingError("%r on %r, which wants %d" % (message, self, self.wanted))
                except CARRIER_ERRORS as error:
                    # The carrier may look alive while this lane is not: only a new carrier mends it.
                    self.session.last_failure = error
                    self.session._lost()
                    if self._reader is reader:
                        await self._changed.wait()
                    continue
                # A session handed over meanwhile recorded `wanted` as it was: consuming more here loses it.
                self.session._check()
                if message.number < self.wanted:
                    continue
                self.missed += message.number - self.wanted
                self.wanted = message.number + 1
                self.session._ack(self, len(encoded))
                if isinstance(message, End):
                    self._ended = True
                    await self._forget_if_done()
                    raise anyio.EndOfStream
                return message

    async def aclose(self) -> None:
        """Send `End` after everything sent before it. The peer's reading ends once it has them all."""
        if self._ending:
            return
        # Another aclose, or a `close`, may end the channel while this one waits: it is ended either way.
        with contextlib.suppress(anyio.ClosedResourceError):
            await self._room(0)
        self.close()

    def close(self) -> None:
        """`aclose` without waiting for room: for where no await may run, such as a cancelled call."""
        # A failed session sends nothing more; one handed over must not number a message its successor numbers too.
        if self._ending or self.session.failure is not None:
            return
        self._ending = True
        self.outbox.push(End(self.outbox.next_number))
        self._queued()
        # A send waiting for room raises once it sees `_ending`.
        self._changed.fire()

    async def delivered(self) -> None:
        """Until the peer's application read everything sent here: for a program about to exit.

        `SessionLost` if the session ends first.
        """
        while self.outbox.entries:
            self.session._check()
            await self._changed.wait()

    async def _room(self, size: int) -> None:
        """Until the outbox has room for *size* bytes. `ClosedResourceError` if the channel ends meanwhile."""
        while not self.outbox.has_room(size):
            self.session._check()
            await self._changed.wait()
            if self._ending:
                raise anyio.ClosedResourceError
        self.session._check()

    def _queued(self) -> None:
        """The newest outbox entry goes straight to the lane when the lane is caught up and has room.

        Otherwise the pump writes it. The pump's wakeup and the lane's checkpoint cost two loop turns a message.
        """
        lane, number = self._lane, self.outbox.next_number - 1
        entry = self.outbox.entries.get(number)
        # `_sent` equals the newest number only while the pump waits: never while it writes an older entry.
        if lane is not None and entry is not None and self._sent == number and lane.send_nowait(entry.encoded):
            self._sent = number + 1
            self.outbox.written(entry)
            # No waiter can act on it: the pump has nothing to write, a push frees no room, and nothing went unwritten.
            return
        self._changed.fire()

    async def _pump(self, lane: Lane) -> None:
        """Write the outbox to *lane*, in number order, until the channel is done or the lane fails.

        It takes the next entry anew after each write: one replaced or dropped meanwhile stays unsent.
        """
        while not self._done:
            entry = self.outbox.next_from(self._sent)
            if entry is None:
                self._sent = self.outbox.next_number
                await self._changed.wait()
                continue
            await lane.send(entry.encoded)
            self._sent = entry.number + 1
            self.outbox.written(entry)
            self._changed.fire()

    async def _acked(self, wanted: int) -> None:
        if self.outbox.acked(wanted):
            self._changed.fire()
            await self._forget_if_done()

    async def _forget_if_done(self) -> None:
        """Both `End`s went through: the channel and its lane go."""
        if self._ended and self._ending and not self.outbox.entries:
            self._done = True
            self.session._forget(self)
            if self._lane is not None:
                await self._detach(self._lane)

    def _attach(self, lane: Lane, reader: BufferedByteReceiveStream, peer_wants: int) -> None:
        self._lane, self._reader = lane, reader
        self._sent = peer_wants
        self._changed.fire()

    async def _detach(self, lane: Lane) -> None:
        if self._lane is lane:
            self._lane = self._reader = None
            self._changed.fire()
        with contextlib.suppress(*CARRIER_ERRORS):
            await lane.aclose()

    def _freeze(self) -> FrozenChannel:
        outbox = self.outbox
        return FrozenChannel(
            self.key,
            self.label,
            self.kind,
            self.opener,
            self.accepted,
            self.wanted,
            self.missed,
            self._ending,
            self._ended,
            outbox.limit,
            outbox.low,
            outbox.next_number,
            outbox.dropped if isinstance(outbox, LossyOutbox) else 0,
            outbox._freeze(),
        )

    @staticmethod
    def _thaw(session: Session, frozen: FrozenChannel) -> AnyChannel:
        channel = CHANNELS[frozen.kind](session, frozen.key, frozen.label, opener=frozen.opener, limit=frozen.limit)
        channel.accepted, channel.wanted, channel.missed = frozen.accepted, frozen.wanted, frozen.missed
        channel._ending, channel._ended = frozen.ending, frozen.ended
        channel.outbox._thaw(frozen)
        return channel


class Channel(ChannelBase):
    """Messages both ways, each delivered once and in order, whatever happens to the carrier.

    A `send` waits for room in the outbox.
    """

    kind = Kind.ORDERED
    _outbox = Outbox
    _carries = Data
    _gaps = False

    async def send(self, payload: bytes) -> None:
        self._check_send(len(payload))
        await self._room(len(payload))
        self.outbox.push(Data(self.outbox.next_number, payload))
        self._queued()

    def send_nowait(self, payload: bytes) -> bool:
        """`send` if the outbox has room now. False, and nothing sent, if it has none."""
        self._check_send(len(payload))
        self.session._check()
        if not self.outbox.has_room(len(payload)):
            return False
        self.outbox.push(Data(self.outbox.next_number, payload))
        self._queued()
        return True

    def _send_past_room(self, payloads: Iterable[bytes]) -> None:
        """Each of *payloads* now, whether or not the outbox has room: for what enters in one step, as a topic's snapshot.

        `ValueError`, and nothing sent, if one is over the peer's message limit.
        """
        payloads = list(payloads)
        for payload in payloads:
            self._check_send(len(payload))
        self.session._check()
        for payload in payloads:
            self.outbox.push(Data(self.outbox.next_number, payload))
            self._queued()

    async def receive(self) -> bytes:
        """The next message. `EndOfStream` once the peer's `End` arrived."""
        message = await self._next()
        if not isinstance(message, Data):
            raise FramingError("%r on %r" % (message, self))
        return message.payload

    @property
    def unwritten(self) -> int:
        """Bytes sent here that no lane has written yet: they wait for room on the lane, or for a carrier."""
        entries = self.outbox.entries
        start = max(self._sent if self._lane is not None else 0, self.outbox.low)
        return sum(
            len(entry.encoded) for number in range(start, self.outbox.next_number) if (entry := entries.get(number))
        )

    async def writable(self) -> None:
        """Until a lane carries the channel and every message sent so far is written to it.

        Build a message here that should be as new as possible, such as a frame
        that is a delta against the one before it. The lane's flow control then
        paces the sender, not the outbox.
        """
        while self._lane is None or self._sent < self.outbox.next_number:
            self.session._check()
            await self._changed.wait()
        self.session._check()


class LossyChannel(Channel):
    """The newest messages, in order: a `send` never waits.

    A full outbox drops its oldest unsent message and counts it in `dropped`.
    A message written to a carrier that then fails is not sent again; the
    receiver counts those in `missed`. `aclose`'s `End` still always arrives.
    """

    kind = Kind.LOSSY
    _outbox = LossyOutbox
    _gaps = True

    @property
    def dropped(self) -> int:
        return cast("LossyOutbox", self.outbox).dropped

    def hold(self, outbox: int) -> None:
        """Hold *outbox* bytes: for a channel the peer opened, before its first send.

        Until then it holds the session's `Settings.outbox`, an ordered channel's room.
        """
        self.outbox = LossyOutbox(outbox)

    async def send(self, payload: bytes) -> None:
        self._check_send(len(payload))
        self.session._check()
        self.outbox.push(Data(self.outbox.next_number, payload))
        self._queued()
        await anyio.lowlevel.checkpoint()


class KeyedChannel(ChannelBase):
    """The newest value per key: a `put` never waits.

    A new value takes the place of the key's value the peer has not acked. A
    carrier that fails costs nothing: the peer gets the newest value of each
    key it lacks. The receiver sees each key's values in the order put, and
    only the newest is sure to arrive.
    """

    kind = Kind.KEYED
    _outbox = KeyedOutbox
    _carries = Put
    _gaps = True

    async def put(self, key: str, value: bytes) -> None:
        self.put_nowait(key, value)
        await anyio.lowlevel.checkpoint()

    def put_nowait(self, key: str, value: bytes) -> None:
        """`put` with no checkpoint after it: for code that may not await."""
        self._check_send(len(key) + len(value))
        self._push(key, value)

    async def remove(self, key: str) -> None:
        """Say *key* is gone: the peer receives an `Update` whose value is None."""
        self.remove_nowait(key)
        await anyio.lowlevel.checkpoint()

    def remove_nowait(self, key: str) -> None:
        """`remove` with no checkpoint after it."""
        self._check_send(len(key))
        self._push(key, None)

    def _push(self, key: str, value: bytes | None) -> None:
        self.session._check()
        self.outbox.push(Put(self.outbox.next_number, key, value), key)
        self._queued()

    async def receive(self) -> Update:
        """The next update. `EndOfStream` once the peer's `End` arrived."""
        message = await self._next()
        if not isinstance(message, Put):
            raise FramingError("%r on %r" % (message, self))
        return Update(message.key, message.payload)


type AnyChannel = Channel | KeyedChannel
CHANNELS: dict[Kind, type[AnyChannel]] = {made.kind: made for made in (Channel, KeyedChannel, LossyChannel)}
"""The class of each kind, to make a channel that a peer attached."""


class Arrived(NamedTuple):
    send: MemoryObjectSendStream[AnyChannel]
    receive: MemoryObjectReceiveStream[AnyChannel]


def _unreserved(label: str) -> str:
    if label.startswith(RESERVED):
        raise ValueError("the label %r is tether's own: it starts with %r" % (label, RESERVED))
    return label


class Session:
    """Channels to one peer. Make one with `Session.dialing`, or take one from `SessionServer.accept`."""

    def __init__(self, ident: str, *, dialer: bool, settings: Settings) -> None:
        self.ident = ident
        self.dialer = dialer
        self.settings = settings
        self.channels: dict[str, AnyChannel] = {}
        self._finished: set[str] = set()
        """Channels done with here that the peer may not be done with: kept until its Hello says so."""
        self._opened = 0
        """Channels this side opened: the number in the next one's key."""
        self.accepted = dialer
        """The application holds it: it dialed it, or `SessionServer.accept` returned it."""
        self._answered = False
        """The listener sent the dialer a `Hello`, here or before a handover: later ones say `resumed`."""
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[AnyChannel](64)
        self._arrivals: dict[str, Arrived] = {}
        """Per reserved label, the channels the peer opened with it."""
        self._acks: dict[str, int] = {}
        self._unacked = 0
        """Bytes read since the last ack went out."""
        self._untaken: set[str] = set()
        """Channels whose lane this side opened on the current carrier, and the peer has not said `Took` for."""
        self._took: list[str] = []
        """Channels whose lane the peer opened and this side took, on the current carrier, since the last control write."""
        self._forgot: list[str] = []
        """Channels forgotten here since the last control write."""
        self._acks_due = Signal()
        self._closing = False
        """Set by `_say_bye`: the control writer sends `Bye`, and the dialer redials no more."""
        self._carrier: Carrier | None = None
        self._run_scope: anyio.CancelScope | None = None
        self._run_tasks: anyio.abc.TaskGroup | None = None
        self.last_failure: Exception | None = None
        """Why the last carrier ended or the last redial failed."""
        self._run_done = anyio.Event()
        self._run_done.set()
        self._failure: SessionLost | None = None
        self._changed = Signal()
        self.carriers = 0
        """Carriers this session has run over."""
        self.peer_linger: float | None = None
        """The linger the peer's last `Hello` named."""
        self.replaces: str | None = None
        """In a dialer: the session it gave up on, which its `Hello` names."""
        self._abandoned: set[AnyChannel] = set()
        """Channels nobody reads any more, which the session reads to the peer's `End` (`abandon`)."""
        self._away: float | None = None
        """In a listener: the `Away` the control writer sends next, and `_away_written` is set once it did."""
        self._away_written = anyio.Event()
        self._away_until: float | None = None
        """In a dialer: until when an `Away` said to wait for the next carrier, past the linger."""

    def abandon(self, channel: AnyChannel) -> None:
        """Close *channel*, and read it to the peer's `End` here, for whoever stopped reading it.

        The session forgets a channel only once both `End`s went through, so
        one whose reader is gone, such as a call whose `Calls.running` ended,
        would stay. What arrives meanwhile is dropped. A reader dies with its
        carrier, so each new carrier starts one again.
        """
        channel.close()
        self._abandoned.add(channel)
        if (tasks := self._live_run_tasks()) is not None:
            tasks.start_soon(self._read_abandoned, channel)

    def _live_run_tasks(self) -> anyio.abc.TaskGroup | None:
        """The current run's task group, unless the run was ended: the next run starts what this one would have.

        A task started in an ended run is never cancelled: anyio stops delivering a cancel once every task it
        reached is done, and the run's group then waits for the newcomer for ever.
        """
        if self._run_scope is None or self._run_scope.cancel_called:
            return None
        return self._run_tasks

    async def _read_abandoned(self, channel: AnyChannel) -> None:
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while True:
                await channel._next()
        self._abandoned.discard(channel)

    @property
    def linger(self) -> float:
        """Seconds a listener waits for its dialer to come back: the dialer's linger, at most this side's."""
        if self.peer_linger is None:
            return self.settings.linger
        return min(self.peer_linger, self.settings.linger)

    @classmethod
    @asynccontextmanager
    async def dialing(
        cls,
        redial: Redial,
        settings: Settings | None = None,
        replaces: str | None = None,
    ) -> AsyncIterator[Session]:
        """A session over whatever *redial* gives for its id, again after each loss, for the life of the block.

        *replaces* names a session this dialer lost and gave up on: the
        listener ends it when this one arrives, so what it held goes at once.

        An error in the block comes out of it bare, not in an `ExceptionGroup`.
        """
        session = cls(secrets.token_hex(16), dialer=True, settings=settings or Settings())
        session.replaces = replaces
        raised: Exception | None = None
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session._dial, redial)
            try:
                yield session
            except Exception as error:
                # Out of the task group first, which would wrap it. `_dial` raises nothing of its own.
                raised = error
            finally:
                with anyio.CancelScope(shield=True), anyio.move_on_after(BYE_TIMEOUT):
                    await session._say_bye()
                session._fail(SessionLost("the session closed"))
                tasks.cancel_scope.cancel()
        if raised is not None:
            raise raised

    @property
    def failure(self) -> SessionLost | None:
        return self._failure

    async def open(self, label: str) -> Channel:
        """An ordered channel: every message arrives, and a full outbox makes a send wait."""
        return await self._open(Channel(self, self._next_key(), _unreserved(label), opener=True))

    async def open_keyed(self, label: str) -> KeyedChannel:
        """A keyed channel: the newest value per key arrives, and a put never waits."""
        return await self._open(KeyedChannel(self, self._next_key(), _unreserved(label), opener=True))

    async def open_lossy(self, label: str, outbox: int) -> LossyChannel:
        """A lossy channel whose outbox holds *outbox* bytes: beyond that its oldest unsent message drops."""
        return await self._open(LossyChannel(self, self._next_key(), _unreserved(label), opener=True, limit=outbox))

    async def open_reserved[C: AnyChannel](self, label: str, kind: type[C] = Channel, outbox: int | None = None) -> C:
        """A channel of class *kind* with a reserved *label*, which the peer takes with `accept_reserved`."""
        if not label.startswith(RESERVED):
            raise ValueError("the label %r does not start with %r" % (label, RESERVED))
        return await self._open(kind(self, self._next_key(), label, opener=True, limit=outbox))

    def _next_key(self) -> str:
        self._opened += 1
        return "%s%d" % ("d" if self.dialer else "l", self._opened - 1)

    def _arrived(self, pattern: str) -> Arrived:
        """The channels the peer opened with a reserved label of *pattern*, kept from the first one on."""
        arrived = self._arrivals.get(pattern)
        if arrived is None:
            arrived = self._arrivals[pattern] = Arrived(*anyio.create_memory_object_stream[AnyChannel](64))
            if self._failure is not None:
                arrived.send.close()
        return arrived

    async def accept_reserved(self, pattern: str) -> AnyChannel:
        """The next channel the peer opened with a reserved label of *pattern*. For tether's own patterns.

        A label's pattern is its part before the first `/`: `~topic/sizes` is of `~topic`.
        """
        try:
            channel = await self._arrived(pattern).receive.receive()
        except anyio.EndOfStream:
            self._check()
            raise
        channel.accepted = True
        return channel

    async def _open[C: AnyChannel](self, channel: C) -> C:
        await anyio.lowlevel.checkpoint_if_cancelled()
        self._check()
        self.channels[channel.key] = channel
        # No await from the line above to here: `_run` attaches the channels it finds, this the rest.
        if (tasks := self._live_run_tasks()) is not None and self._carrier is not None:
            tasks.start_soon(self._guarded, self._attach_opened, self._carrier, channel, 0)
        # Shielded: a cancel here would leave a channel in `channels` that nobody holds.
        await anyio.lowlevel.cancel_shielded_checkpoint()
        return channel

    async def accept(self) -> AnyChannel:
        try:
            channel = await self._accept_receive.receive()
        except anyio.EndOfStream:
            self._check()
            raise
        channel.accepted = True
        return channel

    async def wait_idle(self) -> None:
        """Until every channel is done: both `End`s through, and every message acked."""
        while self.channels:
            self._check()
            await self._changed.wait()

    async def wait_for_carrier(self, number: int = 1) -> None:
        """Until the session runs over a carrier, the *number*-th or a later one."""
        while self._carrier is None or self.carriers < number:
            self._check()
            await self._changed.wait()

    async def wait_for_carrier_end(self, number: int) -> None:
        """Until the session's *number*-th carrier has ended: at once when it runs over another, or none.

        `SessionLost` once the session failed.
        """
        if self.carriers == number and self._carrier is not None:
            await self._run_done.wait()
        self._check()

    async def _say_bye(self) -> None:
        """Send `Bye`, and wait for the listener to end the run in answer.

        A sent `Bye` may still sit in a carrier's buffers, and a carrier closed by
        cancellation drops them. The listener's close is the proof it arrived.
        """
        self._closing = True
        if self._carrier is None:
            return
        self._acks_due.fire()
        await self._run_done.wait()

    async def _wait_for_return(self) -> None:
        """Until a run is on, or the session failed."""
        while self._carrier is None and self._failure is None:
            await self._changed.wait()

    def _check(self) -> None:
        if self._failure is not None:
            raise self._failure

    def _fail(self, failure: SessionLost) -> None:
        if self._failure is None:
            self._failure = failure
        self._accept_send.close()
        for arrived in self._arrivals.values():
            arrived.send.close()
        if self._run_scope is not None:
            self._run_scope.cancel()
        self._changed.fire()
        for channel in self.channels.values():
            channel._changed.fire()

    def _lost(self) -> None:
        """End the run over the current carrier. The dialer then brings another."""
        if self._run_scope is not None:
            self._run_scope.cancel()

    async def _guarded(self, job: Callable[..., Awaitable[None]], *args: object) -> None:
        """Run *job* in the run; a carrier failure in it ends the run."""
        try:
            await job(*args)
        except* CARRIER_ERRORS as group:
            self.last_failure = group.exceptions[0]
            self._lost()

    def _forget(self, channel: ChannelBase) -> None:
        self.channels.pop(channel.key, None)
        self._untaken.discard(channel.key)
        self._finished.add(channel.key)
        self._forgot.append(channel.key)
        self._acks_due.fire()
        self._changed.fire()

    def _ack(self, channel: ChannelBase, size: int) -> None:
        # Only the first ack, or the one that ends the wait, changes what the control writer does.
        first = not self._acks
        self._acks[channel.key] = channel.wanted
        self._unacked += size
        if first or not self._only_acks_wait():
            self._acks_due.fire()

    def _only_acks_wait(self) -> bool:
        return (
            not (self._forgot or self._took or self._closing or self._away is not None)
            and self._unacked < self.settings.outbox // 4
        )

    def _wanted(self) -> dict[str, int]:
        return {key: channel.wanted for key, channel in self.channels.items()}

    def _hello(self, *, resumed: bool = False) -> bytes:
        return frame(
            _encode(
                Hello(
                    self.ident,
                    self._wanted(),
                    self.settings.heartbeat,
                    sorted(self._finished),
                    resumed,
                    self.settings.linger,
                    self.replaces if self.dialer else None,
                )
            )
        )

    def _silence_timeout(self, peer_heartbeat: float) -> float:
        """Seconds without a word from a peer that pings every *peer_heartbeat* seconds."""
        settings = self.settings
        return max(settings.heartbeat_timeout, peer_heartbeat * settings.heartbeat_timeout / settings.heartbeat)

    async def _dial(self, redial: Redial) -> None:
        delay = self.settings.redial_delay
        alone_since = anyio.current_time()
        while self._failure is None and not self._closing:
            try:
                async with redial(self.ident) as carrier:
                    control = await carrier.open(CONTROL)
                    reader = BufferedByteReceiveStream(control)
                    with anyio.fail_after(self.settings.hello_timeout):
                        await control.send(self._hello())
                        answer = _control.decode(await read_message(reader, self.settings.message_limit))
                    if not isinstance(answer, Hello) or answer.session != self.ident:
                        raise FramingError("the listener answered %r" % (answer,))
                    if self.carriers and not answer.resumed:
                        self._fail(SessionLost("the listener forgot the session"))
                        return
                    delay = self.settings.redial_delay
                    self._away_until = None
                    try:
                        await self._run(carrier, control, reader, answer)
                    finally:
                        alone_since = anyio.current_time()
            except* SessionLost as group:
                # The redial factory knows the peer is gone for good: no attempt can bring it back.
                self._fail(group.exceptions[0])
            except* Exception as group:
                # Whatever else the redial factory raises is one failed attempt, kept for the report.
                self.last_failure = group.exceptions[0]
            if self._failure is not None:
                return
            now = anyio.current_time()
            if now - alone_since > self.settings.linger and (self._away_until is None or now > self._away_until):
                waited = now - alone_since
                self._fail(SessionLost("no carrier for %.0f seconds: %s" % (waited, self.last_failure)))
                return
            await anyio.sleep(delay)
            delay = min(delay * 2, self.settings.redial_delay_max)

    async def _take(self, carrier: Carrier, control: Lane, reader: BufferedByteReceiveStream, hello: Hello) -> None:
        """Run over a carrier a returning dialer brought, after the run it replaces has ended."""
        if self._run_scope is not None:
            self._run_scope.cancel()
        await self._run_done.wait()
        if self._failure is not None:
            return
        self.peer_linger = hello.linger
        answer = self._hello(resumed=self._answered)
        # Before the send: one that fails after its bytes left still reached a dialer that then wants `resumed`.
        self._answered = True
        with anyio.fail_after(self.settings.hello_timeout):
            await control.send(answer)
        await self._run(carrier, control, reader, hello)

    async def _run(self, carrier: Carrier, control: Lane, reader: BufferedByteReceiveStream, peer: Hello) -> None:
        """Serve the channels over *carrier* until it fails."""
        wanted = peer.wanted
        self._untaken, self._took = set(), []
        self._run_done = anyio.Event()
        try:
            with anyio.CancelScope() as self._run_scope:
                self.carriers += 1
                for channel in list(self.channels.values()):
                    if channel.key in peer.finished:
                        channel._ended = True
                        await channel._acked(channel.outbox.next_number)
                    else:
                        await channel._acked(wanted.get(channel.key, 0))
                # After the loop: a channel it just forgot is one the peer finished, so no `Forgot` comes for it.
                self._finished = {key for key in self._finished if key in wanted}
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(self._guarded, self._read_control, reader, self._silence_timeout(peer.heartbeat))
                    tasks.start_soon(self._guarded, self._write_control, control)
                    tasks.start_soon(self._guarded, self._accept_lanes, carrier, wanted)
                    self._carrier, self._run_tasks = carrier, tasks
                    for channel in list(self.channels.values()):
                        if channel.opener:
                            tasks.start_soon(
                                self._guarded, self._attach_opened, carrier, channel, wanted.get(channel.key, 0)
                            )
                    for channel in list(self._abandoned):
                        tasks.start_soon(self._read_abandoned, channel)
                    self._changed.fire()
        finally:
            with anyio.CancelScope(shield=True):
                self._carrier = self._run_tasks = None
                self._run_scope = None
                for channel in list(self.channels.values()):
                    if channel._lane is not None:
                        await channel._detach(channel._lane)
                with contextlib.suppress(*CARRIER_ERRORS):
                    await control.aclose()
                self._run_done.set()

    async def _read_control(self, reader: BufferedByteReceiveStream, timeout: float) -> None:
        with anyio.CancelScope() as silence:
            while True:
                silence.deadline = anyio.current_time() + timeout
                message = _control.decode(await read_message(reader, self.settings.message_limit))
                if isinstance(message, Ping):
                    continue
                if isinstance(message, Bye):
                    self._fail(SessionLost("the dialer closed the session"))
                    continue
                if isinstance(message, Away):
                    if self.dialer:
                        self._away_until = anyio.current_time() + message.seconds
                    continue
                if isinstance(message, Forgot):
                    self._finished.discard(message.channel)
                    self._changed.fire()
                    continue
                if isinstance(message, Took):
                    self._untaken.discard(message.channel)
                    self._changed.fire()
                    continue
                if not isinstance(message, Ack):
                    raise FramingError("%r after the hello" % (message,))
                channel = self.channels.get(message.channel)
                if channel is not None:
                    await channel._acked(message.wanted)
        raise TimeoutError("no word from the peer for %g seconds" % (timeout,))

    async def _write_control(self, control: Lane) -> None:
        """Acks as they come due, and a `Ping` after each heartbeat with none.

        One task writes the control lane: a frame from two writers could interleave on it.
        """
        # Everything this side consumed so far, again: the peer may have missed it on the last carrier.
        self._acks.update(self._wanted())
        while True:
            with anyio.move_on_after(self.settings.heartbeat):
                while (
                    not self._acks and not self._forgot and not self._took and not self._closing and self._away is None
                ):
                    await self._acks_due.wait()
            if self._acks and self._only_acks_wait():
                with anyio.move_on_after(self.settings.ack_delay):
                    while self._only_acks_wait():
                        await self._acks_due.wait()
            if self._closing:
                await control.send(frame(_encode(Bye())))
                await anyio.sleep_forever()
            acks, self._acks = self._acks, {}
            self._unacked = 0
            forgot, self._forgot = self._forgot, []
            took, self._took = self._took, []
            away, self._away = self._away, None
            messages: list[ControlMessage] = [
                *(Took(key) for key in took),
                *(Ack(key, wanted) for key, wanted in acks.items()),
                *(Forgot(key) for key in forgot),
                *([Away(away)] if away is not None else []),
            ] or [Ping()]
            encoded = b"".join(frame(_encode(message)) for message in messages)
            # Without the checkpoint an ack joins the reply its message caused, in one write to the link.
            if not control.send_nowait(encoded):
                await control.send(encoded)
            if away is not None:
                self._away_written.set()

    async def _accept_lanes(self, carrier: Carrier, wanted: dict[str, int]) -> None:
        async with anyio.create_task_group() as tasks:
            while True:
                tasks.start_soon(self._attach_accepted, carrier, await carrier.accept(), wanted)

    async def _attach_accepted(self, carrier: Carrier, lane: Lane, wanted: dict[str, int]) -> None:
        reader = BufferedByteReceiveStream(lane)
        try:
            with anyio.fail_after(self.settings.hello_timeout):
                attach = _lane.decode(await read_message(reader, self.settings.message_limit))
            if not isinstance(attach, Attach):
                raise FramingError("a lane began with %r" % (attach,))
        except CARRIER_ERRORS:
            with contextlib.suppress(*CARRIER_ERRORS):
                await lane.aclose()
            return
        self._took.append(attach.channel)
        self._acks_due.fire()
        if attach.channel in self._finished:
            with contextlib.suppress(*CARRIER_ERRORS):
                await lane.aclose()
            return
        channel = self.channels.get(attach.channel)
        if channel is None:
            channel = self.channels[attach.channel] = CHANNELS[attach.kind](
                self, attach.channel, attach.label, opener=False
            )
        channel._attach(lane, reader, wanted.get(attach.channel, 0))
        await self._offer(channel)
        await channel._pump(lane)

    async def _offer(self, channel: AnyChannel) -> None:
        """Queue a channel the peer opened for `accept`, or for `accept_reserved` if its label is reserved.

        A carrier lost mid-send leaves the channel unqueued, so the next lane that attaches it offers it again.
        """
        if channel.accepted or channel._offered:
            return
        reserved = channel.label.startswith(RESERVED)
        queue = self._arrived(channel.label.partition("/")[0]).send if reserved else self._accept_send
        channel._offered = True
        try:
            with contextlib.suppress(anyio.ClosedResourceError):
                await queue.send(channel)
        except BaseException:
            # A send cancelled after a receiver took the item: that receiver set `accepted` in the same step.
            channel._offered = channel.accepted
            raise

    def _freeze(self) -> FrozenSession:
        channels = [channel._freeze() for channel in self.channels.values()]
        return FrozenSession(
            self.ident, self.accepted, self._opened, self.carriers, sorted(self._finished), channels, self.peer_linger
        )

    @classmethod
    def _thaw(cls, frozen: FrozenSession, settings: Settings) -> Session:
        session = cls(frozen.ident, dialer=False, settings=settings)
        session.accepted, session._opened, session.carriers = frozen.accepted, frozen.opened, frozen.carriers
        session._finished = set(frozen.finished)
        session.peer_linger = frozen.peer_linger
        # The predecessor may have answered without a run to count: a dialer that heard it wants `resumed`.
        session._answered = True
        for channel in frozen.channels:
            session.channels[channel.key] = ChannelBase._thaw(session, channel)
        return session

    async def _offer_unaccepted(self) -> None:
        """Queue again, in the order they came, the channels the predecessor's application never accepted."""
        for channel in list(self.channels.values()):
            await self._offer(channel)

    async def _attach_opened(self, carrier: Carrier, channel: AnyChannel, peer_wants: int) -> None:
        while len(self._untaken) >= self.settings.attaching:
            await self._changed.wait()
        if channel.key not in self.channels:
            return
        self._untaken.add(channel.key)
        lane = await carrier.open(channel.key)
        await lane.send(frame(_encode(Attach(channel.key, channel.label, channel.kind))))
        channel._attach(lane, BufferedByteReceiveStream(lane), peer_wants)
        await channel._pump(lane)


def read_handover(handover: bytes) -> Handover:
    """*handover*, read as `SessionServer.running` reads it. `ValueError` if this tether cannot serve it on."""
    try:
        read = _handover.decode(handover)
    except msgspec.DecodeError as error:
        raise ValueError("a handover that does not decode: %s" % (error,)) from error
    if read.version != HANDOVER_VERSION:
        raise ValueError("a handover of version %d; this tether reads %d" % (read.version, HANDOVER_VERSION))
    return read


async def _drain(channel: AnyChannel) -> None:
    """Read *channel* to the peer's `End`, so the session can forget it."""
    with contextlib.suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel._next()


class SessionServer:
    """The listener's side: each carrier that arrives starts a session or resumes one.

    A session whose dialer stays away for its `Session.linger` is lost and forgotten.

    A server can hand its sessions to a successor, such as the program a
    server process execs into: see `hand_over`.
    """

    def __init__(self, tasks: anyio.abc.TaskGroup, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.sessions: dict[str, Session] = {}
        self._tasks = tasks
        self._closed = False
        self._handed_over = False
        self._accept_send, self._accept_receive = anyio.create_memory_object_stream[Session](64)

    @classmethod
    @asynccontextmanager
    async def running(
        cls, settings: Settings | None = None, handover: bytes | None = None
    ) -> AsyncIterator[SessionServer]:
        """A server whose sessions expire while the block runs. On exit every session is lost.

        With *handover*, from a predecessor's `hand_over`, it serves the predecessor's sessions on.
        """
        frozen = None if handover is None else read_handover(handover)
        async with anyio.create_task_group() as tasks:
            server = cls(tasks, settings)
            if frozen is not None:
                server._thaw(frozen)
            try:
                yield server
            finally:
                server._closed = True
                for session in server.sessions.values():
                    session._fail(SessionLost("the server closed"))
                tasks.cancel_scope.cancel()

    async def accept(self) -> Session:
        session = await self._accept_receive.receive()
        session.accepted = True
        return session

    async def announce_handover(self) -> None:
        """Ask each dialer to wait `Settings.handover_wait` for its next carrier, past its linger: call it before `hand_over`.

        It returns once each session with a carrier wrote the `Away` to it, so
        bound it yourself: a carrier can be too slow to take it. A dialer
        without a carrier now hears nothing, and waits only its linger.
        """
        async with anyio.create_task_group() as tasks:
            for session in self.sessions.values():
                if session.failure is None and session._carrier is not None:
                    session._away_written = anyio.Event()
                    session._away = self.settings.handover_wait
                    session._acks_due.fire()
                    tasks.start_soon(session._away_written.wait)

    def hand_over(self) -> bytes:
        """Serve no more, and say what a successor needs to serve every session on: give it to `running`.

        Each session fails here with `HandedOver`, so the application here
        sends and receives nothing more on it. Its dialer comes back to the successor and loses no
        message: the successor resends what the peer has not acked, and the peer
        resends what the application here has not received. What the
        application here did receive, it hands over itself. In the successor,
        `sessions` and each session's `channels` give back what it held, by
        ident and by key. A session or channel it had not accepted yet arrives
        through `accept` again.

        The channels of tether's patterns that the application here held end in
        the successor, as if each pattern's block had exited here: a call in
        flight ends unanswered, an ordered subscription joins again, and a
        keyed or a lossy one ends.
        """
        self._handed_over = True
        handover = self.freeze()
        for session in self.sessions.values():
            session._fail(HandedOver("the server handed the session over"))
        return handover

    def freeze(self) -> bytes:
        """What `hand_over` would give now, changing nothing: to check that a successor reads it, with `read_handover`."""
        live = [session._freeze() for session in self.sessions.values() if session.failure is None]
        return _encode(Handover(HANDOVER_VERSION, live))

    def _thaw(self, handover: Handover) -> None:
        for frozen in handover.sessions:
            session = self.sessions[frozen.ident] = Session._thaw(frozen, self.settings)
            # Its dialer may have heard `Away`, and waits that long for this server to start.
            self._tasks.start_soon(self._expire, session, max(session.linger, self.settings.handover_wait))
            self._tasks.start_soon(session._offer_unaccepted)
            for channel in session.channels.values():
                # A pattern's state stayed with the predecessor: a call's request, say, is read and gone.
                if channel.accepted and channel.label.startswith(RESERVED):
                    channel.close()
                    self._tasks.start_soon(_drain, channel)
        self._tasks.start_soon(self._offer_unaccepted, [s for s in self.sessions.values() if not s.accepted])

    async def _offer_unaccepted(self, sessions: list[Session]) -> None:
        for session in sessions:
            await self._accept_send.send(session)

    async def serve_all(self, arrivals: Arrivals) -> None:
        """Serve every carrier that arrives, each until it fails, then close it. Returns when the listener is gone."""
        async with anyio.create_task_group() as tasks:
            while True:
                try:
                    arrival = await arrivals.accept()
                except anyio.BrokenResourceError:
                    return
                tasks.start_soon(self._serve_arrival, arrival)

    async def _serve_arrival(self, arrival: AbstractAsyncContextManager[Carrier]) -> None:
        with contextlib.suppress(*CARRIER_ERRORS):
            async with arrival as carrier:
                await self.serve(carrier)

    async def serve(self, carrier: Carrier) -> None:
        """Run whichever session the dialer names over *carrier*, until the carrier fails."""
        with contextlib.suppress(*CARRIER_ERRORS):
            with anyio.fail_after(self.settings.hello_timeout):
                control = await carrier.accept()
                reader = BufferedByteReceiveStream(control)
                hello = _control.decode(await read_message(reader, self.settings.message_limit))
            if not isinstance(hello, Hello) or control.label != CONTROL:
                raise FramingError("a carrier began with %r" % (hello,))
            if self._handed_over:
                # No answer: a dialer that hears none tries again, and in time reaches the successor.
                return
            if hello.replaces is not None and (given_up := self.sessions.get(hello.replaces)) is not None:
                given_up._fail(SessionLost("the dialer started over"))
            session = self.sessions.get(hello.session)
            if session is None or session.failure is not None:
                session = self.sessions[hello.session] = Session(hello.session, dialer=False, settings=self.settings)
                await self._accept_send.send(session)
            try:
                await session._take(carrier, control, reader, hello)
            finally:
                if not self._closed:
                    self._tasks.start_soon(self._expire, session)

    async def _expire(self, session: Session, linger: float | None = None) -> None:
        """Forget *session* once it failed; fail it if no carrier brings its dialer back within *linger*, its own by default."""
        linger = session.linger if linger is None else linger
        with anyio.move_on_after(linger) as waited:
            await session._wait_for_return()
        if waited.cancelled_caught:
            session._fail(SessionLost("the dialer stayed away for %g seconds" % (linger,)))
        if session.failure is not None and self.sessions.get(session.ident) is session:
            del self.sessions[session.ident]
