"""Pauses: a pair of sessions that keeps messaging without doing anything else."""

from chief.peers.pauses import Pauses

A = "web:a"
B = "web:b"
C = "web:c"
TALK = ("send_msg",)
WORK = ("shell",)


def make() -> tuple[Pauses, list[tuple[str, str]]]:
    told: list[tuple[str, str]] = []

    async def on_pause(a: str, b: str) -> None:
        told.append((a, b))

    pauses = Pauses(on_pause)
    pauses.sent(A, B)
    return pauses, told


async def round_of(
    pauses: Pauses, first: tuple[str, ...] = TALK, second: tuple[str, ...] = TALK
) -> None:
    """One round: a message passed between A and B, then both turns finish."""
    pauses.sent(A, B)
    await pauses.record_turn(A, first)
    await pauses.record_turn(B, second)


async def empty_rounds(pauses: Pauses, count: int) -> None:
    for _ in range(count):
        await round_of(pauses)


async def test_ten_empty_rounds_in_a_row_pause_the_pair() -> None:
    pauses, told = make()
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)
    await empty_rounds(pauses, 1)
    assert pauses.paused(A, B)
    assert told == [(A, B)]


async def test_a_turn_with_no_tool_is_talk_only() -> None:
    pauses, _ = make()
    for _ in range(10):
        pauses.sent(A, B)
        await pauses.record_turn(A, ())
        await pauses.record_turn(B, TALK)
    assert pauses.paused(A, B)


async def test_a_worker_doing_work_every_round_is_never_paused() -> None:
    # The leader only writes text; the worker runs a tool each round.
    pauses, _ = make()
    for _ in range(12):
        await round_of(pauses, first=TALK, second=WORK)
    assert not pauses.paused(A, B)


async def test_a_work_turn_before_the_others_first_turn_still_breaks_the_row() -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 9)
    pauses.sent(A, B)
    await pauses.record_turn(A, WORK)
    await pauses.record_turn(A, TALK)
    await pauses.record_turn(B, TALK)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)
    await empty_rounds(pauses, 1)
    assert pauses.paused(A, B)


async def test_a_round_with_no_message_breaks_the_row() -> None:
    # A pair that messaged once, then only scheduled text turns: never paused.
    pauses, _ = make()
    for _ in range(12):
        await pauses.record_turn(A, ())
        await pauses.record_turn(B, ())
    assert not pauses.paused(A, B)


async def test_a_round_that_messages_only_a_third_session_breaks_the_row() -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 9)
    # A talks to C, not B: no message passed between A and B this round.
    await pauses.record_turn(A, TALK)
    await pauses.record_turn(B, TALK)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)


async def test_a_ring_of_three_sessions_is_paused() -> None:
    # A to B to C to A, each turn talk only: every pair in the ring is stuck.
    pauses = Pauses(ignore)
    for _ in range(10):
        pauses.sent(A, B)
        pauses.sent(B, C)
        pauses.sent(C, A)
        for thread in (A, B, C):
            await pauses.record_turn(thread, TALK)
    assert sorted(pauses.paused_pairs()) == sorted([(A, B), (A, C), (B, C)])


async def test_a_group_chat_post_that_woke_the_other_counts() -> None:
    # Posts are sent as a squad_post turn; each one woke the other session.
    pauses, _ = make()
    for _ in range(10):
        await round_of(pauses, first=("squad_post",), second=("squad_post",))
    assert pauses.paused(A, B)


async def test_an_owner_message_resets_the_streak() -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 9)
    pauses.owner_spoke(B)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)


async def test_a_paused_pair_is_told_once_and_resume_starts_it_again() -> None:
    pauses, told = make()
    await empty_rounds(pauses, 12)
    assert told == [(A, B)]
    assert pauses.paused_pairs() == [(A, B)]
    assert pauses.resume(A, B)
    assert not pauses.paused(A, B)
    assert not pauses.resume(A, B)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)


async def test_forgetting_a_session_drops_its_pairs() -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 10)
    pauses.forget(A)
    assert not pauses.paused(A, B)
    assert pauses.paused_pairs() == []
    pauses.sent(A, B)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)


async def ignore(a: str, b: str) -> None:
    """Hear a pause and do nothing."""
