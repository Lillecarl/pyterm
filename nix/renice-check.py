"""
`pymux renice` as a person runs it: as the user, with sudo for the part
the kernel refuses. The build sandbox runs at niceness 19 and has no
sudo, so only a guest can lower a niceness. Lillecarl/pyterm#1112.
"""

from __future__ import annotations

import re
import shlex

from vivarium_runner import Machine, Machines


def as_the_user(command: str) -> str:
    "In a login shell, for a person's PATH: the setuid sudo is in /run/wrappers."
    return "runuser -l tester -c " + shlex.quote(command)


def _server_pid(said: str) -> int:
    found = re.search(r"^server (\d+) ", said, re.MULTILINE)
    assert found, f"renice named no server:\n{said}"
    return int(found.group(1))


async def _niceness_of(vm: Machine, pid: int) -> set[int]:
    "Every thread's, where a niceness is a thread's."
    listing = (await vm.succeed(f"ps -L -o nice= -p {pid}")).stdout
    return {int(line) for line in listing.split()}


async def _renice(vm: Machine, *niceness: str) -> int:
    done = await vm.succeed(as_the_user(" ".join(["pymux", "renice", *niceness])))
    print(done.stdout)
    return _server_pid(done.stdout)


async def _pid_of(vm: Machine, program: str) -> int:
    "The one process of the user named `program`, once it runs."
    found = await vm.wait_until_succeeds(f"pgrep -u tester -x {program}", timeout=30)
    return int(found.stdout.split()[0])


async def test(vms: Machines) -> None:
    vm = vms["machine"]
    try:
        await _judge(vm)
    finally:
        await vm.execute("cp -r /home/tester/.local/state/pymux /artifacts/")


async def _judge(vm: Machine) -> None:
    await vm.succeed(as_the_user("pymux new-session -d sleep 600"))
    await _pid_of(vm, "sleep")

    # The default lowers it, which the kernel refuses a user: sudo does it.
    server = await _renice(vm)
    assert await _niceness_of(vm, server) == {-10}

    # A program a person starts after it runs at normal priority.
    await vm.succeed(as_the_user("pymux new-window -d cat"))
    assert await _niceness_of(vm, await _pid_of(vm, "cat")) == {0}

    # Raised again, which a user may do with no sudo.
    assert await _renice(vm, "7") == server
    assert await _niceness_of(vm, server) == {7}

    await vm.succeed(as_the_user("pymux kill-server"))
