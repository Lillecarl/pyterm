"""One ordered channel over one carrier, with no event loop: for a program that asks once and exits.

It speaks to a `SessionServer` as `Session.dialing` does, through `tether.wire`:
HTTP/2 on a connected socket, a control lane that carries `Hello`, and one
channel. It never redials, so a lost carrier ends it with `Lost`. A client
that must outlive a lost carrier or a server's handover uses `Session.dialing`.

The `Hello`, the channel's `Attach` and the first message leave in one write:
a listener reads the control lane first and holds the other lanes until its
session runs. So the first answer comes after one round trip.
"""

from __future__ import annotations

import math
import os
import socket
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final, NoReturn

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
import msgspec

from tether import timing
from tether.wire import (
    CONTROL,
    PREFIX,
    Ack,
    Attach,
    Bye,
    Data,
    End,
    FramingError,
    Hello,
    Ping,
    control_decoder,
    encode,
    encode_label,
    frame,
    lane_decoder,
    message_length,
    request,
)

KEY: Final = "d0"
"""The key of the one channel: the first a dialer opens, as `Session` numbers them."""

MAX_WINDOW: Final = 2**31 - 1
DEFAULT_WINDOW: Final = 65535

ERRORS: Final = (OSError, h2.exceptions.ProtocolError, msgspec.DecodeError, FramingError)
"""What ends the carrier: a socket error, or a peer that breaks HTTP/2 or the session's protocol."""


class Lost(Exception):
    """The carrier ended, or the peer broke the protocol, before the channel did. Nothing redials."""


@dataclass(frozen=True, slots=True)
class Settings:
    """The part of `tether.session.Settings` and `tether.mux.Settings` a one-shot dialer uses, with their defaults."""

    linger: float = 30.0
    """Seconds the listener keeps the session after the carrier goes. It never comes back, so short is kind."""
    hello_timeout: float = 10.0
    heartbeat: float = 5.0
    heartbeat_timeout: float = 20.0
    message_limit: int = 16 << 20
    window: int = 256 * 1024
    bye_timeout: float = 1.0
    """Seconds the goodbye waits for the listener to end the carrier, the proof that `Bye` arrived."""


class BlockingChannel:
    """One ordered channel to a `SessionServer`. Make one with `BlockingChannel.dialing`."""

    def __init__(self, sock: socket.socket, label: str, settings: Settings) -> None:
        self.label = label
        self.settings = settings
        self.ident = os.urandom(16).hex()
        self._sock = sock
        self._h2 = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding=None))
        self._control = 0
        self._lane = 0
        self._control_in = bytearray()
        self._lane_in = bytearray()
        self._received: deque[Data | End] = deque()
        self._sent = 0
        """The number of the next message this side sends."""
        self.wanted = 0
        """The number of the next message this side wants."""
        self._acked = 0
        self._answered = False
        self._silence = settings.heartbeat_timeout
        self._ended = False
        self._lost: str | None = None
        self._closing = False
        """`Bye` went out: the listener's end of the run is now the goodbye, not a failure."""
        self._goodbye = False
        """The listener ended the control lane or the connection: after `Bye`, the proof it arrived."""
        self._patience = timing.Patience(sock)
        self._dialed = self._patience.mark()
        self._heard = self._dialed
        self._wrote_control = time.monotonic()

    @classmethod
    @contextmanager
    def dialing(cls, sock: socket.socket, label: str, settings: Settings | None = None) -> Iterator[BlockingChannel]:
        """A channel labelled *label* over *sock*, connected to a `SessionServer`, for the block.

        The block's end says `Bye`, so the listener forgets the session at once, and closes *sock*.
        """
        channel = cls(sock, label, settings or Settings())
        try:
            channel._start()
            yield channel
        finally:
            channel._bye()
            sock.close()

    def send(self, payload: bytes) -> None:
        """Send one message. `Lost` if the carrier fails first."""
        self._check()
        self._write(self._lane, frame(encode(Data(self._sent, payload))))
        self._sent += 1

    def receive(self, within: float | None = None) -> bytes:
        """The next message. `EOFError` once the peer's `End` arrived.

        `TimeoutError` once *within* seconds from the dialing are over first, counted as the hello
        and silence timeouts are (`tether.timing`), and `Lost` when the carrier fails.
        """
        while not self._received:
            if self._ended:
                raise EOFError
            self._check()
            self._ack()
            self._pump(None if within is None else (self._dialed, within))
        message = self._received.popleft()
        if isinstance(message, End):
            self._ended = True
            raise EOFError
        return message.payload

    def _start(self) -> None:
        h2c = self._h2
        h2c.initiate_connection()
        # As `Mux.over`: a stream window of `window`, and a connection window that never stops a stream.
        h2c.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: self.settings.window})
        h2c.increment_flow_control_window(MAX_WINDOW - DEFAULT_WINDOW)
        self._control = self._open(CONTROL)
        hello = Hello(self.ident, {}, self.settings.heartbeat, [], False, self.settings.linger, None)
        self._write(self._control, frame(encode(hello)), flush=False)
        self._lane = self._open(KEY)
        self._write(self._lane, frame(encode(Attach(KEY, self.label))))

    def _open(self, label: str) -> int:
        ident = self._h2.get_next_available_stream_id()
        self._h2.send_headers(ident, request(b"/" + encode_label(label)))
        return ident

    def _check(self) -> None:
        if self._lost is not None:
            raise Lost(self._lost)

    def _fail(self, reason: str) -> NoReturn:
        if self._lost is None:
            self._lost = reason
        raise Lost(self._lost)

    def _write(self, stream: int, data: bytes, *, flush: bool = True) -> None:
        """Queue *data* on *stream* as the windows allow, reading the peer while a window is shut."""
        view = memoryview(data)
        while view:
            room = min(len(view), self._h2.local_flow_control_window(stream), self._h2.max_outbound_frame_size)
            if room == 0:
                self._flush()
                self._pump(None)
                continue
            self._h2.send_data(stream, bytes(view[:room]))
            view = view[room:]
        if flush:
            self._flush()

    def _write_control(self, *messages: msgspec.Struct) -> None:
        self._write(self._control, b"".join(frame(encode(message)) for message in messages))
        self._wrote_control = time.monotonic()

    def _flush(self) -> None:
        if out := self._h2.data_to_send():
            try:
                self._sock.settimeout(self.settings.heartbeat_timeout)
                self._sock.sendall(out)
            except OSError as error:
                self._fail("the carrier failed: %s" % (error,))

    def _ack(self) -> None:
        if self.wanted != self._acked:
            self._write_control(Ack(KEY, self.wanted))
            self._acked = self.wanted

    def _pump(self, until: tuple[timing.Mark, float] | None) -> None:
        """Read once from the carrier, or send `Ping` when a heartbeat passed.

        `TimeoutError` once *until*, a `mark` and seconds from it, is over.
        """
        patience = self._patience
        if until is not None and (until_left := patience.left(*until)) <= 0:
            raise TimeoutError
        if (silence_left := patience.left(self._heard, self._silence)) <= 0:
            self._fail("no word from the peer for %g seconds" % (self._silence,))
        hello_left = math.inf if self._answered else patience.left(self._dialed, self.settings.hello_timeout)
        if hello_left <= 0:
            self._fail("the peer never answered in %g seconds" % (self.settings.hello_timeout,))
        now = time.monotonic()
        if now - self._wrote_control >= self.settings.heartbeat:
            self._write_control(Ping())
        waits = [silence_left, hello_left, self._wrote_control + self.settings.heartbeat - now]
        if until is not None:
            waits.append(until_left)
        try:
            self._sock.settimeout(max(min(waits), 0.0))
            data = self._sock.recv(1 << 16)
        except TimeoutError:
            return
        except OSError as error:
            self._fail("the carrier failed: %s" % (error,))
        if not data:
            self._fail("the peer closed the carrier")
        self._heard = patience.mark()
        try:
            for event in self._h2.receive_data(data):
                self._dispatch(event)
        except ERRORS as error:
            self._fail("the peer broke the protocol: %s" % (error,))
        self._flush()

    def _dispatch(self, event: h2.events.Event) -> None:
        match event:
            case h2.events.DataReceived(stream_id=stream, data=data, flow_controlled_length=length):
                self._h2.acknowledge_received_data(length, stream)
                if stream == self._control:
                    self._control_in += data
                    self._read_control()
                elif stream == self._lane:
                    self._lane_in += data
                    self._read_lane()
            case (
                h2.events.ResponseReceived(stream_id=stream, headers=headers)
                | h2.events.TrailersReceived(stream_id=stream, headers=headers)
            ):
                self._status(stream, dict(headers or []))
            case h2.events.StreamEnded(stream_id=stream) | h2.events.StreamReset(stream_id=stream):
                if self._closing and stream == self._control:
                    self._goodbye = True
                elif stream in (self._control, self._lane) and not self._ended:
                    self._fail("the peer ended stream %d" % (stream,))
            case h2.events.ConnectionTerminated(error_code=code):
                if self._closing:
                    self._goodbye = True
                else:
                    self._fail("the peer closed the connection: %r" % (code,))
            case _:
                pass

    def _status(self, stream: int, headers: dict[bytes, bytes]) -> None:
        if (http := headers.get(b":status", b"200")) != b"200":
            self._fail("HTTP status %s on stream %d" % (http.decode(), stream))
        if (status := headers.get(b"grpc-status", b"0")) != b"0":
            self._fail("grpc-status %s on stream %d" % (status.decode(), stream))

    def _messages(self, buffer: bytearray) -> Iterator[bytes]:
        while len(buffer) >= PREFIX.size:
            length = message_length(bytes(buffer[: PREFIX.size]), self.settings.message_limit)
            if len(buffer) < PREFIX.size + length:
                return
            message = bytes(buffer[PREFIX.size : PREFIX.size + length])
            del buffer[: PREFIX.size + length]
            yield message

    def _read_control(self) -> None:
        for encoded in self._messages(self._control_in):
            message = control_decoder.decode(encoded)
            if isinstance(message, Hello):
                if self._answered or message.session != self.ident:
                    raise FramingError("the listener answered %r" % (message,))
                self._answered = True
                settings = self.settings
                self._silence = max(
                    settings.heartbeat_timeout, message.heartbeat * settings.heartbeat_timeout / settings.heartbeat
                )
            elif not self._answered:
                raise FramingError("%r before the hello" % (message,))
            # Took, Ack, Forgot, Ping, Away: one carrier, no resends, so nothing here depends on them.

    def _read_lane(self) -> None:
        for encoded in self._messages(self._lane_in):
            message = lane_decoder.decode(encoded)
            if not isinstance(message, (Data, End)) or message.number != self.wanted:
                raise FramingError("%r on the channel, which wants %d" % (message, self.wanted))
            self.wanted += 1
            self._received.append(message)

    def _bye(self) -> None:
        """Ack what was read and say `Bye`, then wait a moment for the listener to end the carrier."""
        if self._lost is not None or not self._control:
            return
        try:
            if self.wanted != self._acked:
                self._write_control(Ack(KEY, self.wanted), Bye())
            else:
                self._write_control(Bye())
            self._closing = True
            until = (self._patience.mark(), self.settings.bye_timeout)
            while not self._goodbye:
                self._pump(until)
        except Lost, TimeoutError:
            pass
