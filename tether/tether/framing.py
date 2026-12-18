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
    """The next whole message. `EndOfStream` only between messages; `IncompleteRead` inside one.

    A cancelled read loses nothing: the prefix stays in the buffer until the
    whole message is there, and `receive_exactly` keeps what it read so far.
    """
    while len(head := stream.buffer[: PREFIX.size]) < PREFIX.size:
        try:
            stream.feed_data(await stream.receive_stream.receive())
        except anyio.EndOfStream:
            if head:
                raise anyio.IncompleteRead from None
            raise
    flags, length = PREFIX.unpack(head)
    if flags != UNCOMPRESSED:
        raise FramingError("a compressed message (flags %#x): no codec is agreed" % (flags,))
    if length > limit:
        raise FramingError("a message of %d bytes, over the limit of %d" % (length, limit))
    return (await stream.receive_exactly(PREFIX.size + length))[PREFIX.size :]
