"""
The SSH servers a backhaul test dials: asyncssh's, in this process, and
a real openssh sshd, which is what a pymux link rides. pymux's
`tests/test_openssh_interop.py` found what sshd needs in the sandbox:
an absolute path, its log level in the config and never `-d`, and a
user database whose shell exists (`nss_wrapper`).
"""

from __future__ import annotations

import contextlib
import grp
import os
import pwd
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Final

import asyncssh

__all__ = ["SSHD", "Connect", "an_asyncssh_server", "an_openssh_server"]

SSHD: Final = os.environ.get("ZMQLAB_SSHD", "")
NSS_WRAPPER: Final = os.environ.get("ZMQLAB_NSS_WRAPPER", "")
LOGIN_SHELL: Final = os.environ.get("ZMQLAB_LOGIN_SHELL", "/bin/sh")
#: Seconds sshd has to listen.
SSHD_STARTS_IN: Final = 10.0

#: What opens one SSH connection to a server under test.
type Connect = Callable[[], contextlib.AbstractAsyncContextManager[asyncssh.SSHClientConnection]]


class Open(asyncssh.SSHServer):
    "A server that lets anyone in and opens any Unix socket they ask for: a lab's, on loopback."

    def begin_auth(self, username: str) -> bool:
        return False

    def unix_connection_requested(self, dest_path: str) -> bool:
        return True


@contextlib.asynccontextmanager
async def an_asyncssh_server() -> AsyncIterator[Connect]:
    key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.listen("127.0.0.1", 0, server_factory=Open, server_host_keys=[key])
    port = server.sockets[0].getsockname()[1]
    try:
        yield lambda: asyncssh.connect(
            "127.0.0.1", port, known_hosts=None, username="lab", client_keys=None, agent_path=None
        )
    finally:
        server.close()
        await server.wait_closed()


def _a_user_with_a_shell(where: Path) -> str:
    "The name sshd accepts for this uid: the sandbox's shell does not exist, so nss_wrapper names one that does."
    me = pwd.getpwuid(os.getuid())
    if not NSS_WRAPPER:
        return me.pw_name
    (where / "passwd").write_text("%s:x:%d:%d:lab:%s:%s\n" % (me.pw_name, me.pw_uid, me.pw_gid, where, LOGIN_SHELL))
    try:
        group = grp.getgrgid(me.pw_gid).gr_name
    except KeyError:
        group = me.pw_name
    (where / "group").write_text("%s:x:%d:\n" % (group, me.pw_gid))
    os.environ["LD_PRELOAD"] = NSS_WRAPPER
    os.environ["NSS_WRAPPER_PASSWD"] = str(where / "passwd")
    os.environ["NSS_WRAPPER_GROUP"] = str(where / "group")
    return me.pw_name


@contextlib.contextmanager
def an_openssh_server(where: Path) -> Iterator[Connect]:
    "A real sshd on loopback, and what connects to it with the one key it trusts."
    keys = {}
    for name in ("host_key", "client_key"):
        keys[name] = where / name
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(keys[name]), "-N", "", "-q"], check=True)
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        port = held.getsockname()[1]
    who = _a_user_with_a_shell(where)
    (where / "sshd_config").write_text(
        "\n".join(
            [
                "Port %d" % (port,),
                "ListenAddress 127.0.0.1",
                "HostKey %s" % (keys["host_key"],),
                "AuthorizedKeysFile %s.pub" % (keys["client_key"],),
                "PidFile %s" % (where / "sshd.pid",),
                "StrictModes no",
                "UsePAM no",
                "PasswordAuthentication no",
                "KbdInteractiveAuthentication no",
                "LogLevel DEBUG1",
                # What the backhaul rides: a channel to a Unix socket.
                "AllowStreamLocalForwarding yes",
                "",
            ]
        )
    )
    log = where / "sshd.log"
    running = subprocess.Popen(
        [SSHD, "-f", str(where / "sshd_config"), "-D", "-e"], stdout=log.open("w"), stderr=subprocess.STDOUT
    )
    # sshd says nothing when it listens, so its port is asked until it answers.
    ends_at = time.monotonic() + SSHD_STARTS_IN
    while time.monotonic() < ends_at:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        if running.poll() is not None:
            raise RuntimeError("sshd died: %s" % (log.read_text(),))
        time.sleep(0.05)
    else:
        running.kill()
        raise RuntimeError("sshd never listened on %d." % (port,))
    try:
        yield lambda: asyncssh.connect(
            "127.0.0.1", port, known_hosts=None, client_keys=[str(keys["client_key"])], username=who, agent_path=None
        )
    finally:
        running.terminate()
        running.wait(timeout=5)
        print("--- sshd said ---\n%s" % (log.read_text(),))
