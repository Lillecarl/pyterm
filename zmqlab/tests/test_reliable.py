"""
The protocol of `zmqlab.reliable`, with the network played by hand:
each test loses, repeats, reorders or restarts what a reconnect does.
"""

from __future__ import annotations

from zmqlab.reliable import InOrder, Numbered, Outbox


def deliver(receiver: InOrder[int], messages: list[Numbered[int]]) -> list[int]:
    ready: list[int] = []
    for message in messages:
        ready += receiver.arrived(message)
    return ready


def sent(outbox: Outbox[int], count: int) -> list[Numbered[int]]:
    return [outbox.numbered(outbox.sent) for _ in range(count)]


def acknowledge(outbox: Outbox[int], receiver: InOrder[int]) -> None:
    ack = receiver.ack
    assert ack is not None
    outbox.acked(ack)


def test_the_interleave_a_reconnect_gives_comes_out_in_order():
    outbox: Outbox[int] = Outbox()
    messages = sent(outbox, 40)
    measured = [*range(12), 20, 12, 21, 13, 22, 14, 23, 15, 24, 16, 25, 17, 26, 18, 27, 19, *range(28, 40)]
    assert deliver(InOrder(), [messages[number] for number in measured]) == list(range(40))


def test_a_lost_message_comes_with_the_resend_and_once():
    outbox: Outbox[int] = Outbox()
    receiver: InOrder[int] = InOrder()
    messages = sent(outbox, 5)
    assert deliver(receiver, [messages[number] for number in (0, 1, 3, 4)]) == [0, 1]
    assert receiver.ack is not None and receiver.ack.gap, "3 and 4 wait for 2"
    acknowledge(outbox, receiver)
    assert sorted(outbox.unacked) == [2, 3, 4]
    assert deliver(receiver, outbox.again()) == [2, 3, 4]
    acknowledge(outbox, receiver)
    assert outbox.unacked == {}
    assert receiver.ack is not None and not receiver.ack.gap


def test_a_duplicate_is_dropped():
    outbox: Outbox[int] = Outbox()
    messages = sent(outbox, 3)
    assert deliver(InOrder(), [messages[0], messages[1], messages[1], messages[0], messages[2]]) == [0, 1, 2]


def test_an_ack_for_another_sender_changes_nothing():
    outbox: Outbox[int] = Outbox()
    sent(outbox, 3)
    receiver: InOrder[int] = InOrder()
    deliver(receiver, sent(Outbox(), 3))
    acknowledge(outbox, receiver)
    assert sorted(outbox.unacked) == [0, 1, 2]


def test_a_restarted_receiver_starts_where_the_sender_still_holds():
    """
    The first receiver acknowledged 0 to 4 and died. A new one first
    hears number 7, whose base says the sender holds 5 and up: it waits
    for those, and the resend brings them.
    """
    outbox: Outbox[int] = Outbox()
    messages = sent(outbox, 10)
    first: InOrder[int] = InOrder()
    deliver(first, messages[:5])
    acknowledge(outbox, first)

    second: InOrder[int] = InOrder()
    assert deliver(second, [outbox.again()[2]]) == []
    assert second.expected == 5
    assert deliver(second, outbox.again()) == [5, 6, 7, 8, 9]


def test_a_restarted_sender_starts_the_numbering_over():
    receiver: InOrder[int] = InOrder()
    old: Outbox[int] = Outbox()
    deliver(receiver, [*sent(old, 3)[:2], old.numbered(99)])
    assert receiver.held, "the old sender's 2 never came"
    assert deliver(receiver, sent(Outbox(), 2)) == [0, 1]
    assert receiver.held == {}
