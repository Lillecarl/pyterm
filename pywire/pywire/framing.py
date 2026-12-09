"""Messages on a byte stream, delimited the way gRPC delimits them.

Each message is one flag byte, its length as four big-endian bytes, then the
message: gRPC's Length-Prefixed-Message. msgspec decodes only whole buffers,
so a stream needs this to say where one ends. A WebSocket message or an HTTP/2
gRPC call carries the same messages, which is what lets an edge translate.
"""

from __future__ import annotations

import struct
from typing import Final

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream

PREFIX: Final = struct.Struct(">BI")
UNCOMPRESSED: Final = 0


class FramingError(Exception):
    """The stream holds something that is not a message this side reads."""


def frame(message: bytes) -> bytes:
    return PREFIX.pack(UNCOMPRESSED, len(message)) + message


async def read_message(stream: BufferedByteReceiveStream, limit: int) -> bytes:
    """The next whole message. `EndOfStream` only between messages; `IncompleteRead` inside one."""
    try:
        head = await stream.receive_exactly(PREFIX.size)
    except anyio.IncompleteRead:
        if stream.buffer:
            raise
        raise anyio.EndOfStream from None
    flags, length = PREFIX.unpack(head)
    if flags != UNCOMPRESSED:
        raise FramingError("a compressed message (flags %#x): no codec is agreed" % (flags,))
    if length > limit:
        raise FramingError("a message of %d bytes, over the limit of %d" % (length, limit))
    return await stream.receive_exactly(length)
