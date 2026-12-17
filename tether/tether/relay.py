"""Join this process's stdin and stdout to a Unix socket: `python -m tether.relay PATH`.

An SSH server that refuses every forward still runs a command. The dialer
runs this one in an exec channel, and the channel's stdio becomes one
connection to the listener's socket, with the mux over it.
"""

from __future__ import annotations

import os
import sys

import anyio
import anyio.abc

CHUNK = 65536


async def _read(fd: int) -> bytes:
    while True:
        await anyio.wait_readable(fd)
        try:
            return os.read(fd, CHUNK)
        except BlockingIOError:
            continue


async def _write(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        await anyio.wait_writable(fd)
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            continue


async def _inbound(source: int, socket: anyio.abc.SocketStream) -> None:
    while data := await _read(source):
        await socket.send(data)
    await socket.send_eof()


async def _outbound(socket: anyio.abc.SocketStream, sink: int) -> None:
    try:
        while True:
            await _write(sink, await socket.receive(CHUNK))
    except anyio.EndOfStream:
        pass
    finally:
        os.close(sink)


async def relay(path: str, source: int, sink: int) -> None:
    """Carry bytes both ways; the end of the socket ends the relay.

    Closing stdout is not always an EOF: an sshd built without USE_PIPES gives
    the command one socketpair for stdin and stdout. So the relay exits and
    does not wait for stdin, or a dialer would never learn the listener is gone.
    """
    os.set_blocking(source, False)
    os.set_blocking(sink, False)
    async with await anyio.connect_unix(path) as socket, anyio.create_task_group() as tasks:
        tasks.start_soon(_inbound, source, socket)
        await _outbound(socket, sink)
        tasks.cancel_scope.cancel()


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: python -m tether.relay PATH")
    try:
        anyio.run(relay, sys.argv[1], sys.stdin.fileno(), sys.stdout.fileno())
    except* (anyio.BrokenResourceError, OSError) as group:
        sys.exit("tether.relay: %s" % (group.exceptions[0],))


if __name__ == "__main__":
    main()
