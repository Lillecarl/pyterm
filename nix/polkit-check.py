"""
The polkit agent against the real polkitd, logind and polkit's helper.
`pymux/tests/test_polkit_bus.py` judges pymux's reading of polkit against
fakes; only a guest runs polkit itself. Lillecarl/pyterm#1096.

The user logs in on tty1, and that login starts the server, which
registers for its session (`pymux/polkit/agent.py`). A process the
guest's agent starts is in no session and in no slice of the user's,
so polkitd can place neither the agent nor a subject started there:
pkcheck runs in a pane, where a person's requests come from. A client
attached through `script` shows the box, and the phase types into it
through a fifo.
"""

from __future__ import annotations

import shlex

import anyio
from vivarium_runner import Machine, Machines

USER = "tester"
PASSWORD = "the-password"
KEYS = "/tmp/client-keys"
SCREEN = "/tmp/client-screen"
ACTION = "org.freedesktop.policykit.exec"
#: Longer than `GUARD_SECONDS` in `pymux/layout/auth_box.py`: the box
#: drops keys that come sooner after it shows.
AFTER_THE_GUARD = 1.0


def as_the_user(command: str) -> str:
    return "runuser -l %s -c %s" % (USER, shlex.quote(command))


async def test(vms: Machines) -> None:
    vm = vms["machine"]
    try:
        await _judge(vm)
    finally:
        await vm.execute("cp -r /home/%s/.local/state/pymux /artifacts/" % (USER,))
        await vm.execute("cp /tmp/*.log /tmp/*.exit %s /artifacts/" % (SCREEN,))


async def _login(vm: Machine) -> None:
    "A login on tty1 that starts the server, through PAM as `login` makes one: vivarium's guests run no getty."
    started = "pymux new-session -d sleep 600; exec sleep infinity"
    await vm.succeed(
        "systemd-run --unit=login-%s -p PAMName=login -p User=%s -p TTYPath=/dev/tty1"
        " -p StandardInput=tty -p StandardOutput=tty /bin/sh -lc %s" % (USER, USER, shlex.quote(started))
    )
    await vm.wait_until_succeeds(as_the_user("pymux has-session"), timeout=60)


async def _judge(vm: Machine) -> None:
    await _login(vm)
    await vm.succeed(as_the_user("pymux set-option -g polkit-agent on"))
    await _attach(vm)
    await vm.wait_until_succeeds(
        as_the_user("pymux display-message -p '#{polkit_agent}' | grep -x serving"),
        timeout=60,
    )

    # A wrong password first: the helper says no, and the box asks again
    # on the same cookie. Then the right one, and polkitd says yes.
    await _ask(vm, "right")
    await _type(vm, "wrong\r")
    await _shows(vm, "Try again")
    await anyio.sleep(AFTER_THE_GUARD)
    await _type(vm, PASSWORD + "\r")
    assert await _exit_of(vm, "right") == 0

    # Escape refuses: pkcheck says the request was dismissed.
    await _ask(vm, "refused")
    await _type(vm, "\x1b")
    assert await _exit_of(vm, "refused") == 3

    await vm.succeed(as_the_user("pymux kill-server"))


async def _attach(vm: Machine) -> None:
    "A client on a pty, reading its keys from a fifo a sleeping writer holds open."
    await vm.succeed(
        as_the_user(
            "rm -f %s; mkfifo %s; (sleep infinity > %s 2>&1 < /dev/null &); "
            "TERM=xterm-256color setsid script -qfc 'stty rows 30 cols 100; pymux attach' %s < %s > /dev/null 2>&1 &"
            % (KEYS, KEYS, KEYS, SCREEN, KEYS)
        )
    )
    await vm.wait_until_succeeds(as_the_user("pymux list-clients | grep ."), timeout=60)


async def _ask(vm: Machine, name: str) -> None:
    """
    pkcheck in a window the client looks at, for the shell that waits on
    it; once the box shows it. The screen is cleared as the user: root
    may not write a file of another user's in /tmp (`fs.protected_regular`).
    """
    await vm.succeed(as_the_user(": > %s" % (SCREEN,)))
    checked = "pkcheck --action-id %s --process $$ --allow-user-interaction > /tmp/%s.log 2>&1; echo $? > /tmp/%s.exit"
    checked %= (ACTION, name, name)
    await vm.succeed(as_the_user("pymux new-window %s" % (shlex.quote("sh -c " + shlex.quote(checked)),)))
    await _shows(vm, "Escape refuses")
    await anyio.sleep(AFTER_THE_GUARD)


async def _shows(vm: Machine, text: str) -> None:
    await vm.wait_until_succeeds("grep -aq %s %s" % (shlex.quote(text), SCREEN), timeout=60)


async def _type(vm: Machine, keys: str) -> None:
    "As the user: root may not open a fifo of another user's in /tmp (`fs.protected_fifos`)."
    await vm.succeed(as_the_user("printf %%s %s > %s" % (shlex.quote(keys), KEYS)))


async def _exit_of(vm: Machine, name: str) -> int:
    found = await vm.wait_until_succeeds("cat /tmp/%s.exit" % (name,), timeout=60)
    return int(found.stdout.strip())
