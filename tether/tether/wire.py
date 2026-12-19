"""What crosses a carrier, with no I/O: the gRPC call that opens a lane, a message's frame, and the session's messages.

The async session (`tether.session`) and the blocking dialer
(`tether.blocking`) both speak through this module, so they send the same
bytes. It imports no event loop: a one-shot command line client loads it alone.
"""

from __future__ import annotations

import struct
from collections.abc import Sequence
from enum import StrEnum
from typing import Final
from urllib.parse import quote, unquote

import msgspec

PREFIX: Final = struct.Struct(">BI")
"""gRPC's Length-Prefixed-Message: a flag byte, then the message's length as four big-endian bytes."""
UNCOMPRESSED: Final = 0

CONTENT_TYPE: Final = (b"content-type", b"application/grpc")

Headers = Sequence[tuple[bytes, bytes]]
"""Headers a dialer adds to every request it sends."""

RESERVED = "~"
"""Labels that start with this belong to tether: `Session.accept` never returns their channels."""

CONTROL = RESERVED + "control"
"""The label of a carrier's control lane."""


class FramingError(Exception):
    """The stream holds something that is not a message this side reads."""


def frame(message: bytes) -> bytes:
    return PREFIX.pack(UNCOMPRESSED, len(message)) + message


def message_length(prefix: bytes, limit: int) -> int:
    """The length a message's *prefix* names. `FramingError` for one this side does not read."""
    flags, length = PREFIX.unpack(prefix)
    if flags != UNCOMPRESSED:
        raise FramingError("a compressed message (flags %#x): no codec is agreed" % (flags,))
    if length > limit:
        raise FramingError("a message of %d bytes, over the limit of %d" % (length, limit))
    return length


def request(
    path: bytes, scheme: bytes = b"http", authority: bytes = b"tether", extra: Headers = ()
) -> list[tuple[bytes, bytes]]:
    """The headers of a gRPC call to *path*, with *extra* after them."""
    return [
        (b":method", b"POST"),
        (b":scheme", scheme),
        (b":authority", authority),
        (b":path", path),
        (b"te", b"trailers"),
        CONTENT_TYPE,
        *extra,
    ]


def encode_label(label: str) -> bytes:
    """A label as a header value: percent-encoded, with `/` kept so a label can name a gRPC method."""
    return quote(label, safe="/").encode()


def decode_label(value: bytes) -> str:
    return unquote(value.decode("ascii", errors="replace"))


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


type ControlMessage = Hello | Ack | Forgot | Took | Ping | Bye | Away
type LaneMessage = Attach | Data | Put | End

encode = msgspec.msgpack.Encoder().encode
control_decoder = msgspec.msgpack.Decoder(ControlMessage)
lane_decoder = msgspec.msgpack.Decoder(LaneMessage)
