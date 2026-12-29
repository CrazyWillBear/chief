"""Pauses: a pair of sessions that keeps messaging without doing anything else."""

import pytest

from chief.peers.pauses import Pauses

A = "web:a"
B = "web:b"
SEND_TO_B = (("send_msg", B),)
SEND_TO_A = (("send_msg", A),)


def make() -> tuple[Pauses, list[tuple[str, str]]]:
    told: list[tuple[str, str]] = []

    async def on_pause(a: str, b: str) -> None:
        told.append((a, b))

    pauses = Pauses(on_pause)
    pauses.note(A, B)
    return pauses, told


async def empty_rounds(pauses: Pauses, count: int) -> None:
    for _ in range(count):
        await pauses.record_turn(A, SEND_TO_B, owner=False)
        await pauses.record_turn(B, SEND_TO_A, owner=False)


async def test_ten_empty_rounds_in_a_row_pause_the_pair() -> None:
    pauses, told = make()
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)
    await empty_rounds(pauses, 1)
    assert pauses.paused(A, B)
    assert told == [(A, B)]


async def test_a_turn_with_no_tool_counts_as_empty() -> None:
    pauses, _ = make()
    for _ in range(10):
        await pauses.record_turn(A, (), owner=False)
        await pauses.record_turn(B, SEND_TO_A, owner=False)
    assert pauses.paused(A, B)


@pytest.mark.parametrize("productive", [(("shell", ""),), (("send_msg", "web:c"),)])
async def test_a_tool_other_than_a_send_to_the_partner_resets_the_streak(
    productive: tuple[tuple[str, str], ...],
) -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 9)
    await pauses.record_turn(A, productive, owner=False)
    await pauses.record_turn(B, SEND_TO_A, owner=False)
    await empty_rounds(pauses, 9)
    assert not pauses.paused(A, B)
    await empty_rounds(pauses, 1)
    assert pauses.paused(A, B)


async def test_an_owner_message_resets_the_streak() -> None:
    pauses, _ = make()
    await empty_rounds(pauses, 9)
    await pauses.record_turn(A, SEND_TO_B, owner=True)
    await pauses.record_turn(B, SEND_TO_A, owner=False)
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
