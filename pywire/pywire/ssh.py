"""Lanes as SSH channels: each lane is a channel to a Unix socket.

The dialer opens a lane with a direct-streamlocal channel to the far side's
socket (`UnixPathOverSSH`). The far side opens one by connecting to a socket
the dialer forwards back with streamlocal-forward (`UnixListenerOverSSH`).
OpenSSH allows both by default (`AllowStreamLocalForwarding yes`), and
`MaxSessions` does not count them: it counts session channels only.

SSH gives each channel its own window, so a lane nobody reads stops only
itself. `Sockets` does the rest; this module adapts asyncssh's streams.
"""

from __future__ import annotations

import contextlib
import secrets
import shlex
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import anyio.abc
import anyio.lowlevel
import asyncssh

from pywire import mux, sockets
from pywire.carrier import Carrier

SSH_ERRORS = (asyncssh.Error, asyncssh.ChannelListenError, OSError)
"""ChannelListenError, for a refused forward, derives from neither of the others."""


class ForwardingRefused(ConnectionRefusedError):
    """The server would not forward a socket either way, or the socket is not there.

    OpenSSH answers both with the same reason code (serverloop.c), so they are one error.
    """


class SSHStream(anyio.abc.ByteStream):
    """One SSH channel, as an anyio byte stream."""

    def __init__(self, reader: asyncssh.SSHReader[bytes], writer: asyncssh.SSHWriter[bytes]) -> None:
        self._reader = reader
        self._writer = writer
        self._closed = False

    async def send(self, item: bytes) -> None:
        if self._closed:
            raise anyio.ClosedResourceError
        try:
            self._writer.write(item)
            await self._writer.drain()
        except SSH_ERRORS as exc:
            raise anyio.BrokenResourceError from exc

    async def receive(self, max_bytes: int = 65536) -> bytes:
        if self._closed:
            raise anyio.ClosedResourceError
        try:
            data = await self._reader.read(max_bytes)
        except SSH_ERRORS as exc:
            raise anyio.BrokenResourceError from exc
        if not data:
            raise anyio.EndOfStream
        return data

    async def send_eof(self) -> None:
        await anyio.lowlevel.checkpoint()
        try:
            self._writer.write_eof()
        except SSH_ERRORS as exc:
            raise anyio.BrokenResourceError from exc

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._closed = True
        self._writer.close()


class UnixPathOverSSH(anyio.abc.ByteStreamConnectable):
    """A Unix socket on the far side of an SSH connection."""

    def __init__(self, connection: asyncssh.SSHClientConnection, path: str) -> None:
        self.connection = connection
        self.path = path

    async def connect(self) -> SSHStream:
        try:
            reader, writer = await self.connection.open_unix_connection(self.path)
        except SSH_ERRORS as exc:
            raise ForwardingRefused("no channel to %s: %s" % (self.path, exc)) from exc
        return SSHStream(reader, writer)


class RelayOverSSH(anyio.abc.ByteStreamConnectable):
    """A Unix socket on the far side, reached through the stdio of a command.

    The fallback for a server that refuses forwarding (`DisableForwarding
    yes`): one exec channel runs `pywire.relay`, which carries one connection
    to the socket. Lanes then share that channel, so the mux goes over it.
    """

    def __init__(self, connection: asyncssh.SSHClientConnection, path: str, python: str = "python3") -> None:
        self.connection = connection
        self.command = shlex.join([python, "-m", "pywire.relay", path])

    async def connect(self) -> RelayStream:
        try:
            process = await self.connection.create_process(self.command, encoding=None)
        except SSH_ERRORS as exc:
            raise ConnectionRefusedError("no session for %s: %s" % (self.command, exc)) from exc
        return RelayStream(process)


class RelayStream(SSHStream):
    """The relay's stdio. When its output ends with a failed exit, a read says why."""

    REPORT_TIMEOUT = 2.0
    """Seconds to wait for the exit status and stderr once the output ended."""

    def __init__(self, process: asyncssh.SSHClientProcess[bytes]) -> None:
        super().__init__(process.stdout, process.stdin)
        self._process = process

    async def receive(self, max_bytes: int = 65536) -> bytes:
        try:
            return await super().receive(max_bytes)
        except anyio.EndOfStream, anyio.BrokenResourceError:
            if (failure := await self._failure()) is not None:
                raise anyio.BrokenResourceError(failure) from None
            raise

    async def _failure(self) -> str | None:
        """What the relay said as it failed, or None for a clean exit or no answer."""
        with anyio.move_on_after(self.REPORT_TIMEOUT):
            completed = await self._process.wait()
            if completed.exit_status == 0:
                return None
            stderr = completed.stderr
            said = stderr.decode(errors="replace").strip() if isinstance(stderr, bytes) else ""
            return "the relay exited with %s: %s" % (completed.exit_status, said or "no message")
        return None


class UnixListenerOverSSH(anyio.abc.Listener[anyio.abc.ByteStream]):
    """A Unix socket the far side listens on, whose connections come back as SSH channels.

    OpenSSH leaves the socket file behind (`StreamLocalBindUnlink no`), so a
    path serves one listener: name a fresh one each time. The far side's
    `sockets.BackDirectory` removes the file when its carrier closes.
    """

    def __init__(
        self,
        server: asyncssh.SSHListener,
        arrivals: tuple[anyio.abc.ObjectSendStream[SSHStream], anyio.abc.ObjectReceiveStream[SSHStream]],
    ) -> None:
        self._server = server
        self._send, self._arrived = arrivals

    @classmethod
    async def create(
        cls, connection: asyncssh.SSHClientConnection, path: str, backlog: int = 64
    ) -> UnixListenerOverSSH:
        send, receive = anyio.create_memory_object_stream[SSHStream](backlog)

        def arrive(reader: asyncssh.SSHReader[bytes], writer: asyncssh.SSHWriter[bytes]) -> None:
            try:
                send.send_nowait(SSHStream(reader, writer))
            except anyio.WouldBlock, anyio.ClosedResourceError:
                writer.close()

        def handler() -> Callable[[asyncssh.SSHReader[bytes], asyncssh.SSHWriter[bytes]], None]:
            return arrive

        try:
            server = await connection.start_unix_server(handler, path)
        except SSH_ERRORS as exc:
            raise ForwardingRefused("the far side will not listen on %s: %s" % (path, exc)) from exc
        return cls(server, (send, receive))

    async def accept(self) -> SSHStream:
        try:
            return await self._arrived.receive()
        except anyio.EndOfStream:
            raise anyio.ClosedResourceError from None

    async def serve(
        self,
        handler: Callable[[anyio.abc.ByteStream], Any],  # Any: anyio's own signature
        task_group: anyio.abc.TaskGroup | None = None,
    ) -> None:
        async with contextlib.AsyncExitStack() as stack:
            if task_group is None:
                task_group = await stack.enter_async_context(anyio.create_task_group())
            while True:
                task_group.start_soon(handler, await self.accept())

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._send.close()
        self._server.close()


@dataclass(frozen=True, slots=True)
class FarSide:
    """Where the far side listens, by the way a dialer may come."""

    sockets: str
    """A `SocketsServer`'s socket, for a dialer whose forwards get through."""
    mux: str
    """A `MuxArrivals` socket, for a dialer that comes through the relay."""
    backs: str
    """The `sockets.BackDirectory` of the `SocketsServer`: each forward's socket goes in it."""
    python: str = "python3"
    """The far side's Python with pywire, which runs the relay."""


@asynccontextmanager
async def dialing(
    connection: asyncssh.SSHClientConnection,
    far: FarSide,
    settings: sockets.Settings | None = None,
) -> AsyncIterator[Carrier]:
    """A carrier over *connection*: a lane per SSH channel if the server forwards, else the mux over the relay.

    Only `ForwardingRefused` sends the dialer to the relay: a forward that got
    through and then failed, such as a slow greeting, is an error of its own.
    The refusal rides along as a note on whatever the relay raises.
    """
    back = secrets.token_hex(16)
    async with contextlib.AsyncExitStack() as stack:
        try:
            carrier: Carrier = await stack.enter_async_context(
                sockets.Sockets.dialing(
                    await UnixListenerOverSSH.create(connection, f"{far.backs}/{back}"),
                    UnixPathOverSSH(connection, far.sockets),
                    back,
                    settings,
                )
            )
        except ForwardingRefused as refused:
            try:
                link = await RelayOverSSH(connection, far.mux, far.python).connect()
                carrier = await stack.enter_async_context(mux.Mux.over(link, mux.Side.DIALER))
            except Exception as relay_failure:
                relay_failure.add_note("forwards refused first: %s" % (refused,))
                raise
        yield carrier
