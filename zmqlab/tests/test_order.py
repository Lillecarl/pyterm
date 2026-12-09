from __future__ import annotations

from zmqlab.order import InOrder, Numbered


def arrive(in_order: InOrder[int], sender: int, numbers: list[int]) -> list[int]:
    ready: list[int] = []
    for number in numbers:
        ready += in_order.arrived(Numbered(sender, number, number))
    return ready


def test_the_interleave_a_reconnect_gives_comes_out_in_order():
    measured = [*range(12), 20, 12, 21, 13, 22, 14, 23, 15, 24, 16, 25, 17, 26, 18, 27, 19, *range(28, 40)]
    assert arrive(InOrder(), 1, measured) == list(range(40))


def test_a_duplicate_is_dropped():
    assert arrive(InOrder(), 1, [0, 1, 1, 0, 2]) == [0, 1, 2]


def test_a_new_sender_starts_over_and_drops_what_the_old_one_left_held():
    in_order: InOrder[int] = InOrder()
    assert arrive(in_order, 1, [0, 2]) == [0]
    assert arrive(in_order, 2, [0, 1]) == [0, 1]
    assert in_order.held == {}
