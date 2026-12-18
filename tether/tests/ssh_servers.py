"""The SSH servers a carrier test dials: asyncssh's, in this process, and a real openssh sshd.

sshd needs three things in the build sandbox: an absolute path, its log level
in the config and never `-d` (which serves one connection), and a user
database whose shell exists (`nss_wrapper`).
"""

from __future__ import annotations

import contextlib
import grp
import os
import pwd
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Final

import anyio
import asyncssh

SSHD: Final = os.environ.get("TETHER_SSHD", "")
NSS_WRAPPER: Final = os.environ.get("TETHER_NSS_WRAPPER", "")
LOGIN_SHELL: Final = os.environ.get("TETHER_LOGIN_SHELL", "/bin/sh")
SSHD_STARTS_IN: Final = 10.0
"""Seconds sshd has to listen."""

type Connect = Callable[[], contextlib.AbstractAsyncContextManager[asyncssh.SSHClientConnection]]
"""What opens one SSH connection to a server under test."""


class Open(asyncssh.SSHServer):
    """Lets anyone in, and forwards any Unix socket either way: a test's, on loopback."""

    def begin_auth(self, username: str) -> bool:
        return False

    def unix_connection_requested(self, dest_path: str) -> bool:
        return True

    def unix_server_requested(self, listen_path: str) -> bool:
        return True


@contextlib.asynccontextmanager
async def an_asyncssh_server() -> AsyncIterator[Connect]:
    key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.listen("127.0.0.1", 0, server_factory=Open, server_host_keys=[key])
    port = server.sockets[0].getsockname()[1]
    try:
        yield lambda: asyncssh.connect(
            "127.0.0.1", port, known_hosts=None, username="test", client_keys=None, agent_path=None
        )
    finally:
        server.close()
        await server.wait_closed()


async def _a_user_with_a_shell(where: anyio.Path) -> tuple[str, dict[str, str]]:
    """The name sshd accepts for this uid, and sshd's environment.

    The sandbox's shell does not exist, so nss_wrapper names one that does. Only
    sshd gets it: this process outlives the files it points at.
    """
    me = pwd.getpwuid(os.getuid())
    if not NSS_WRAPPER:
        return me.pw_name, dict(os.environ)
    await (where / "passwd").write_text(
        "%s:x:%d:%d:test:%s:%s\n" % (me.pw_name, me.pw_uid, me.pw_gid, where, LOGIN_SHELL)
    )
    try:
        group = grp.getgrgid(me.pw_gid).gr_name
    except KeyError:
        group = me.pw_name
    await (where / "group").write_text("%s:x:%d:\n" % (group, me.pw_gid))
    return me.pw_name, {
        **os.environ,
        "LD_PRELOAD": NSS_WRAPPER,
        "NSS_WRAPPER_PASSWD": str(where / "passwd"),
        "NSS_WRAPPER_GROUP": str(where / "group"),
    }


async def _a_free_port() -> int:
    async with await anyio.create_tcp_listener(local_host="127.0.0.1") as held:
        return held.extra(anyio.abc.SocketAttribute.local_port)


@contextlib.asynccontextmanager
async def an_openssh_server(where: anyio.Path, config: Sequence[str] = ()) -> AsyncIterator[Connect]:
    """A real sshd on loopback with OpenSSH's defaults, and what connects to it with the one key it trusts.

    `config` holds sshd_config lines that depart from the defaults.
    """
    keys = {name: where / name for name in ("host_key", "client_key")}
    for path in keys.values():
        key = asyncssh.generate_private_key("ssh-ed25519")
        key.write_private_key(str(path))
        await path.chmod(0o600)
        key.write_public_key(str(path) + ".pub")
    port = await _a_free_port()
    who, environment = await _a_user_with_a_shell(where)
    await (where / "sshd_config").write_text(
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
                *config,
                "",
            ]
        )
    )
    log = where / "sshd.log"
    with open(log, "wb") as output:
        process = await anyio.open_process(
            [SSHD, "-f", str(where / "sshd_config"), "-D", "-e"], stdout=output, stderr=output, env=environment
        )
    try:
        # sshd says nothing when it listens, so its port is asked until it answers.
        with anyio.fail_after(SSHD_STARTS_IN):
            while True:
                if process.returncode is not None:
                    raise RuntimeError("sshd died: %s" % (await log.read_text(),))
                with contextlib.suppress(OSError):
                    await (await anyio.connect_tcp("127.0.0.1", port)).aclose()
                    break
                await anyio.sleep(0.05)
        yield lambda: asyncssh.connect(
            "127.0.0.1", port, known_hosts=None, client_keys=[str(keys["client_key"])], username=who, agent_path=None
        )
    finally:
        with anyio.CancelScope(shield=True):
            if process.returncode is None:
                process.terminate()
            await process.wait()
            print("--- sshd said ---\n%s" % (await log.read_text(),))
