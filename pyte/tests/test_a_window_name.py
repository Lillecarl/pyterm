"""
`ESC k <name> ST`: screen's and tmux's way for a program to name its
window. Lillecarl/pyterm#1045.
"""

from __future__ import annotations

from pyte.screen import Screen
from pyte.streams import Stream


def a_screen() -> tuple[Screen, Stream]:
    screen = Screen(4, 40, write_process_input=lambda reply: None)
    return screen, Stream(screen)


def first_row(screen: Screen) -> str:
    return "".join(screen.page.data_buffer[0][column].char for column in range(40)).rstrip()


def test_a_screen_that_names_windows_takes_the_name_and_draws_nothing():
    screen, stream = a_screen()
    names: list[str] = []
    screen.rename_func = names.append
    stream.feed("before\x1bkvim notes.txt\x1b\\after")
    assert names == ["vim notes.txt"]
    assert first_row(screen) == "beforeafter"


def test_the_name_may_end_with_the_eight_bit_terminator_and_may_be_empty():
    screen, stream = a_screen()
    names: list[str] = []
    screen.rename_func = names.append
    stream.feed("\x1bkone\x9c\x1bk\x1b\\")
    assert names == ["one", ""]


def test_a_cancelled_name_names_nothing():
    screen, stream = a_screen()
    names: list[str] = []
    screen.rename_func = names.append
    stream.feed("\x1bkhalf\x18after")
    assert names == []
    assert first_row(screen) == "after"


def test_a_screen_with_nobody_to_tell_reads_it_as_xterm_does():
    "xterm has no ESC k: the name draws, as it does in xterm."
    screen, stream = a_screen()
    stream.feed("\x1bkname\x1b\\")
    assert first_row(screen) == "name"
