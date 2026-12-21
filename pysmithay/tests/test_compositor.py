"""
The compositor against real Wayland clients.

`client.py` draws pixels it knows, so the frame and the damage that come
back can be compared exactly. foot is a real program, which only has to
show up and draw something.
"""

from __future__ import annotations

import contextlib
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

CLIENT = Path(__file__).with_name("client.py")


def pump(compositor, until, timeout=10.0):
    """
    Run the compositor until `until(events)` holds for every event seen.

    The complaint is built after the deadline, so it names everything
    that did arrive.
    """
    seen = []
    deadline = time.monotonic() + timeout
    while not until(seen):
        left = deadline - time.monotonic()
        if left <= 0:
            pytest.fail("gave up waiting; saw %r" % (seen,))
        select.select(compositor.fds(), [], [], min(left, 0.1))
        events = compositor.dispatch()
        seen.extend(events)
        for toplevel in {event[1] for event in commits(events)}:
            # A window that drew and closed in one batch is gone: KeyError,
            # as pymux hears it for any closed window.
            with contextlib.suppress(KeyError):
                compositor.frame_done(toplevel, int(time.monotonic() * 1000) & 0xFFFFFFFF)
    return seen


def sockets_in(directory: str) -> set[str]:
    """
    The sockets in a directory. Not every name: a Wayland client makes
    its shared memory as a file there and removes it at once, and a
    listing between the two sees it.
    """
    return {path.name for path in Path(directory).iterdir() if path.is_socket()}


def launch(compositor, *command):
    env = dict(os.environ, WAYLAND_DISPLAY=compositor.socket_name)
    return subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def commits(events):
    return [event for event in events if event[0] == "commit"]


def test_a_client_finds_the_socket(compositor):
    assert compositor.socket_name
    assert (Path(os.environ["XDG_RUNTIME_DIR"]) / compositor.socket_name).exists()


def test_the_first_frame_is_the_buffer_as_rgba(compositor):
    client = launch(compositor, sys.executable, str(CLIENT))
    events = pump(compositor, lambda seen: len(commits(seen)) >= 1)

    assert ("title", 1, "probe") in events
    assert ("app_id", 1, "pysmithay.probe") in events
    assert commits(events)[0] == ("commit", 1, [(0, 0, 64, 32)])
    width, height, rgba = compositor.frame(1)
    assert (width, height) == (64, 32)
    assert rgba == bytes([0x33, 0x66, 0x99, 0xFF]) * (64 * 32)

    client.stdin.close()
    pump(compositor, lambda seen: ("closed", 1) in seen)
    client.wait(10)


def test_the_second_frame_names_only_what_changed(compositor):
    client = launch(compositor, sys.executable, str(CLIENT))
    events = pump(compositor, lambda seen: len(commits(seen)) >= 2)

    assert commits(events)[1] == ("commit", 1, [(10, 5, 4, 4)])
    width, _height, rgba = compositor.frame(1)

    def pixel(x, y):
        start = (y * width + x) * 4
        return rgba[start : start + 4]

    assert pixel(10, 5) == bytes([0xFF, 0x00, 0x00, 0xFF])
    assert pixel(13, 8) == bytes([0xFF, 0x00, 0x00, 0xFF])
    assert pixel(14, 8) == bytes([0x33, 0x66, 0x99, 0xFF])

    client.stdin.close()
    pump(compositor, lambda seen: ("closed", 1) in seen)
    client.wait(10)
    assert compositor.toplevels() == []


def test_a_window_that_drew_wants_a_frame_until_it_is_told(compositor):
    "The probe asks for a frame with its first buffer, and waits for it."
    client = launch(compositor, sys.executable, str(CLIENT))
    seen = []
    deadline = time.monotonic() + 10
    # Not `pump`, which tells every window that committed.
    while not commits(seen):
        assert time.monotonic() < deadline, seen
        select.select(compositor.fds(), [], [], 0.1)
        seen.extend(compositor.dispatch())
    assert compositor.wants_frame(1)
    compositor.frame_done(1, 0)
    assert not compositor.wants_frame(1)

    client.stdin.close()
    pump(compositor, lambda seen: ("closed", 1) in seen)
    client.wait(10)


def test_a_window_says_which_connection_its_client_took(compositor, tmp_path):
    "And which process it is, for a program that found the socket itself. Lillecarl/pyterm#1062."
    first = launch(compositor, sys.executable, str(CLIENT))
    pump(compositor, lambda seen: ("toplevel", 1, 0, first.pid) in seen)

    before = sockets_in(os.environ["XDG_RUNTIME_DIR"])
    tag, fd = compositor.connect()
    assert tag != 0
    env = dict(os.environ, WAYLAND_SOCKET=str(fd))
    second = subprocess.Popen([sys.executable, str(CLIENT)], env=env, pass_fds=[fd], stdin=subprocess.PIPE)
    os.close(fd)
    # Its peer is whoever made the pair, which says nothing.
    earlier = pump(compositor, lambda seen: any(event[:3] == ("toplevel", 2, tag) for event in seen))
    assert sockets_in(os.environ["XDG_RUNTIME_DIR"]) == before

    first.stdin.close()
    second.stdin.close()
    pump(compositor, lambda seen: all(("closed", id) in earlier + seen for id in (1, 2)))
    first.wait(10)
    second.wait(10)


@pytest.mark.parametrize(
    ("scale", "flags", "told"),
    [(1.5, [], "60 40 180"), (2.0, ["--integer"], "45 30 240")],
    ids=["fractional", "integer"],
)
def test_a_scaled_window_lays_out_small_and_draws_dense(compositor, scale, flags, told):
    "The canvas is the pixels asked for, and the window's buffer lands on them one to one."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("scale_client.py")), *flags)
    try:
        pump(compositor, lambda seen: ("toplevel", 1, 0, client.pid) in seen)
        compositor.configure(1, 90, 60, scale)
        # The first frame at the new size is the clear colour, before the
        # client has drawn into it.
        red = bytes([0xFF, 0x00, 0x00, 0xFF])
        pump(compositor, lambda seen: commits(seen) and compositor.frame(1)[2][-4:] == red)
        assert client.stdout.readline().decode().strip() == told
        width, height, rgba = compositor.frame(1)
        assert (width, height) == (90, 60)
        assert rgba[:4] == bytes([0x33, 0x66, 0x99, 0xFF])
        assert rgba[-8:-4] == bytes([0x33, 0x66, 0x99, 0xFF])
    finally:
        client.kill()
        print(client.communicate()[0].decode(errors="replace"))


def test_a_scale_that_is_not_positive_is_refused(compositor):
    client = launch(compositor, sys.executable, str(CLIENT))
    try:
        pump(compositor, lambda seen: ("toplevel", 1, 0, client.pid) in seen)
        with pytest.raises(ValueError):
            compositor.configure(1, 90, 60, 0.0)
    finally:
        client.kill()
        client.wait(10)


def test_a_window_draws_no_title_bar_of_its_own(compositor):
    "It asks for client side and is told server side: the pane draws the frame."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("decoration_client.py")))
    pump(compositor, lambda _seen: client.poll() is not None)
    assert client.stdout.read().decode().strip() == "2"


def test_shutdown_lets_the_socket_go(compositor):
    "On the owner's thread, whichever thread frees it later. Lillecarl/pyterm#644."
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / compositor.socket_name
    assert path.exists()
    compositor.shutdown()
    assert not path.exists()
    with pytest.raises(OSError):
        compositor.dispatch()


def test_a_window_names_the_pointer_it_wants(compositor):
    "Lillecarl/pyterm#652."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("pointer_client.py")))
    try:
        pump(compositor, lambda seen: commits(seen))
        compositor.pointer_motion(1, 5.0, 5.0, 1)
        pump(compositor, lambda seen: ("pointer", 1, "pointer") in seen)
    finally:
        client.kill()
        client.wait(10)


def test_a_smooth_scroll_is_continuous_in_the_windows_own_pixels(compositor):
    "Lillecarl/pyterm#654."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("pointer_client.py")))
    try:
        pump(compositor, lambda seen: commits(seen))
        compositor.configure(1, 128, 64, 2.0)
        compositor.pointer_motion(1, 5.0, 5.0, 1)
        compositor.pointer_scroll_smooth(1, 40.0, 2)
        lines = []
        pump(compositor, lambda _seen: _read_until(client, lines, "axis"))
        # 2 is `wl_pointer.axis_source.continuous`. The axis line, and
        # not the last: the scroll can reach the client during the
        # roundtrip before it prints "ready". Lillecarl/pyterm#670.
        assert [line for line in lines if line.startswith("axis")] == ["axis 2 20"]
    finally:
        client.kill()
        client.wait(10)


def test_a_window_the_pointer_left_gets_a_leave(compositor):
    "Lillecarl/pyterm#901."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("pointer_client.py")))
    try:
        pump(compositor, lambda seen: commits(seen))
        compositor.pointer_motion(1, 5.0, 5.0, 1)
        # Another window's leave is not this one's: the scroll after it
        # still reaches this window, and no leave comes before it.
        compositor.pointer_leave(2, 2)
        compositor.pointer_scroll(1, 3)
        lines = []
        pump(compositor, lambda _seen: _read_until(client, lines, "axis"))
        assert "leave" not in lines
        compositor.pointer_leave(1, 4)
        pump(compositor, lambda _seen: _read_until(client, lines, "leave"))
    finally:
        client.kill()
        client.wait(10)


def test_text_no_key_types_reaches_a_window_as_text(compositor):
    "é and an emoji, which xkb's default keymap has no key for. Lillecarl/pyterm#626."
    client = launch(compositor, sys.executable, str(CLIENT.with_name("text_input_client.py")))
    try:
        events = pump(compositor, lambda seen: any(event[0] == "toplevel" for event in seen))
        (toplevel,) = [event[1] for event in events if event[0] == "toplevel"]
        # No text input is enabled until the window has the keyboard.
        assert not compositor.commit_text("too soon")

        # The key that brings the text moves the keyboard too, and the
        # window enables text input a dispatch later: the text waits.
        compositor.focus(toplevel)
        assert compositor.commit_text("é😀")
        lines = []
        pump(compositor, lambda _seen: _read_until(client, lines, "text"))
        assert [line for line in lines if line.startswith("text")] == ["text é😀"]
    finally:
        client.kill()
        client.wait(10)


def _read_until(client, lines, prefix):
    "Take what the client printed so far, and say whether a line starts with `prefix`."
    os.set_blocking(client.stdout.fileno(), False)
    text = client.stdout.read()
    if text:
        lines.extend(text.decode().splitlines())
    return any(line.startswith(prefix) for line in lines)


def test_a_real_terminal_draws(compositor):
    "foot asks for a size, gets one, and paints something that is not blank."
    foot = launch(compositor, "foot", "--override=main.font=DejaVu Sans Mono:size=8", "sh", "-c", "sleep 30")
    try:
        events = pump(compositor, lambda seen: any(event[0] == "commit" and event[2] for event in seen), 20.0)
        (toplevel,) = compositor.toplevels()
        width, height, rgba = compositor.frame(toplevel)
        assert width > 0 and height > 0
        assert len(set(rgba[i : i + 4] for i in range(0, len(rgba), 4))) > 1, "a frame of one colour"
        assert any(event[0] == "app_id" and event[2] == "foot" for event in events)
    finally:
        foot.kill()
        output = foot.communicate()[0].decode(errors="replace")
        print(output)
