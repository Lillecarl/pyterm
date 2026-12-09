"""
`ZMQ_USE_FD` takes a socket that listens, not one already connected:
why the SSH backhaul listens on Unix sockets of its own and does not
hand a channel to ZeroMQ (`zmqlab.backhaul`).

**ZeroMQ owns the descriptor it is given.** A Python socket that still
holds it closes it when collected, and libzmq aborts the whole process
on the next poll: "Bad file descriptor (src/epoll.cpp:86)". So the socket
lets go of it with `detach()` once ZeroMQ has it.
"""

from __future__ import annotations

import signal
import socket
import sys

import anyio
import zmq


async def test_a_listening_socket_of_ours_serves_a_bind(context, tmp_path):
    "A socket made and listened on here, then given to ZeroMQ: it accepts on it as on its own."
    path = str(tmp_path / "ours.sock")
    held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    held.bind(path)
    held.listen()
    binds = context.socket(zmq.DEALER)
    binds.setsockopt(zmq.USE_FD, held.detach())
    binds.bind("ipc://" + path)
    dials = context.socket(zmq.DEALER)
    dials.connect("ipc://" + path)
    with anyio.fail_after(5):
        await dials.send(b"hello")
        assert await binds.recv() == b"hello"


#: One end of a connected pair given to a bind, and bytes sent at the other.
GIVES_A_CONNECTED_SOCKET = """
import socket, sys, time, zmq
near, far = socket.socketpair()
binds = zmq.Context().socket(zmq.DEALER)
binds.setsockopt(zmq.USE_FD, far.detach())
binds.bind("ipc://" + sys.argv[1])
print("bound", flush=True)
near.sendall(b"\\xff" + bytes(8) + b"\\x7f")
time.sleep(2)
print("alive", flush=True)
"""


async def test_a_connected_socket_aborts_the_process(tmp_path):
    """
    One end of a connected pair, given the same way. The bind returns,
    and once bytes arrive libzmq aborts the whole process: it calls
    `accept()` on the socket, which a connected one refuses. So a channel
    is never handed to ZeroMQ: one mistake there would end the server.
    """
    with anyio.fail_after(10):
        done = await anyio.run_process(
            [sys.executable, "-c", GIVES_A_CONNECTED_SOCKET, str(tmp_path / "unused.sock")], check=False
        )
    assert done.stdout == b"bound\n"
    assert done.returncode == -signal.SIGABRT
