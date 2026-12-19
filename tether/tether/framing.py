"""Messages on an anyio byte stream, delimited the way gRPC delimits them (`tether.wire.frame`).

msgspec decodes only whole buffers, so a stream needs the frame to say where
one ends. A WebSocket message or an HTTP/2 gRPC call carries the same
messages, which is what lets an edge translate.
"""

from __future__ import annotations

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream

from tether.wire import PREFIX, message_length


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
    length = message_length(head, limit)
    return (await stream.receive_exactly(PREFIX.size + length))[PREFIX.size :]
