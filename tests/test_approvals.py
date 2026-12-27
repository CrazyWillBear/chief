"""Approval broker: numbered cards, first answer wins, expiry, withdraw."""

import asyncio

import pytest

from chief.approval_answers import parse_answer
from chief.approvals import (
    PENDING_EXPIRY_SECONDS,
    Answer,
    Approval,
    ApprovalBroker,
    Card,
    Settled,
)


async def send(card: Card) -> None:
    pass


def asking(broker: ApprovalBroker, thread_key: str = "cli:t") -> asyncio.Task[Approval]:
    return asyncio.create_task(broker.ask(thread_key, "ok?", send))


def test_parse_answer_maps_verdicts() -> None:
    assert parse_answer(" YES ") is Approval.ONCE
    assert parse_answer("always allow") is Approval.ALWAYS
    assert parse_answer("a") is Approval.ALWAYS
    assert parse_answer("hmm let me think") is Approval.DENY


async def test_yes_answer_approves_once() -> None:
    broker = ApprovalBroker()
    task = asking(broker)
    await asyncio.sleep(0.01)
    assert broker.resolve("cli:t", " YES 1 ") is True
    assert await task is Approval.ONCE


async def test_always_answer_is_carried_through() -> None:
    broker = ApprovalBroker()
    task = asking(broker)
    await asyncio.sleep(0.01)
    assert broker.resolve("cli:t", "always 1") is True
    assert await task is Approval.ALWAYS


async def test_ordinary_text_never_resolves_a_card() -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: "ok?", send)
    for text in ("yes", "always", "hmm", "no", "maybe 1", "yes 1 please"):
        assert broker.resolve("cli:t", text) is False
    assert broker.pending("cli:t") == [card]


@pytest.mark.parametrize(
    ("text", "verdict"),
    [("yes 1", Approval.ONCE), ("always #1", Approval.ALWAYS), ("NO 1", Approval.DENY)],
)
async def test_numbered_answer_resolves_that_card(text: str, verdict: Approval) -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: "ok?", send)
    assert broker.resolve("cli:t", "yes 9") is False
    assert broker.resolve("cli:other", "yes 1") is False
    assert broker.resolve("cli:t", text) is True
    assert await card.future == Answer(verdict)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("yes", Answer(Approval.ONCE)),
        ("always", Answer(Approval.ALWAYS)),
        ("no", Answer(Approval.DENY)),
        (" not now ", Answer(Approval.DENY, "not now")),
    ],
)
async def test_answer_card_matches_by_question_and_keeps_reason(
    text: str, expected: Answer
) -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: "run it?", send)
    assert broker.answer_card("cli:t", "something else", text) is False
    assert broker.answer_card("cli:other", "run it?", text) is False
    assert broker.answer_card("cli:t", "run it?\n", text) is True
    assert await card.future == expected


async def test_ask_times_out_closed_and_drops_the_card() -> None:
    broker = ApprovalBroker(timeout=0.02)
    assert await broker.ask("cli:t", "ok?", send) is Approval.DENY
    assert broker.pending("cli:t") == []


async def test_a_cancelled_ask_leaves_no_card_behind() -> None:
    broker = ApprovalBroker()
    task = asking(broker)
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.pending("cli:t") == []


async def test_unrelated_thread_is_not_consumed() -> None:
    broker = ApprovalBroker(timeout=0.05)
    task = asking(broker)
    await asyncio.sleep(0.01)
    assert broker.resolve("cli:other", "yes 1") is False
    assert broker.resolve("cli:t", "yes 1") is True
    assert await task is Approval.ONCE


async def test_park_returns_a_numbered_card_and_answer_by_id_resolves_it() -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: f"ok #{n}?", send)
    assert card.id == 1
    assert card.question == "ok #1?"
    assert broker.answer(1, "no", "not now") is True
    assert broker.answer(1, "yes") is False  # first answer wins
    assert await card.future == Answer(Approval.DENY, "not now")


async def test_resolve_answers_the_card_it_numbers() -> None:
    broker = ApprovalBroker()
    first = await broker.park("cli:t", lambda n: "a", send)
    second = await broker.park("cli:t", lambda n: "b", send)
    assert broker.resolve("cli:t", f"yes {first.id}") is True
    assert await first.future == Answer(Approval.ONCE)
    assert broker.pending("cli:t") == [second]


async def test_withdraw_only_from_the_owning_thread() -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: "a", send)
    assert broker.withdraw(card.id, "cli:other") is False
    assert broker.withdraw(card.id, "cli:t") is True
    assert await card.future is Settled.WITHDRAWN
    assert broker.withdraw(card.id, "cli:t") is False


async def test_parked_card_expires() -> None:
    assert PENDING_EXPIRY_SECONDS == 48 * 3600
    broker = ApprovalBroker(expiry=0.01)
    card = await broker.park("cli:t", lambda n: "a", send)
    assert await asyncio.wait_for(card.future, 1) is Settled.EXPIRED
    assert broker.pending("cli:t") == []


async def test_pending_lists_open_cards_oldest_first() -> None:
    """A dashboard client tapping in after cards were raised must still be able
    to render them — not stall silently (#267 AC4)."""
    broker = ApprovalBroker()
    assert broker.pending("cli:t") == []
    first = await broker.park("cli:t", lambda n: "a", send)
    await broker.park("cli:other", lambda n: "b", send)
    third = await broker.park("cli:t", lambda n: "c", send)
    assert broker.pending("cli:t") == [first, third]


async def test_a_card_that_cannot_be_sent_is_dropped() -> None:
    broker = ApprovalBroker()

    async def dead(card: Card) -> None:
        raise RuntimeError("channel is gone")

    with pytest.raises(RuntimeError):
        await broker.park("cli:t", lambda n: "a", dead)
    assert broker.pending("cli:t") == []


async def test_approvals_command_lists_every_open_card_with_its_age() -> None:
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    broker = ApprovalBroker()
    command = approvals_command(broker)
    owner = Message(channel="web", sender="owner", thread_key="web:main", text="")
    assert await command("", owner) == "no approvals waiting"
    card = await broker.park("web:my-portfolio", lambda n: f"Run trade #{n}?\nx", send)
    card.opened -= 2 * 3600 + 5 * 60
    await broker.park("imessage:+1", lambda n: "Send it?", send)
    out = await command("", owner)
    assert "#1 web:my-portfolio · 2h 5m · Run trade #1?" in out
    assert "#2 imessage:+1 · 0m · Send it?" in out
    assert "yes N" in out, "it says how to answer"


async def test_a_card_shown_elsewhere_is_answered_there_and_only_there() -> None:
    broker = ApprovalBroker()
    card = await broker.park("web:a", lambda n: "ok?", send)
    second = await broker.park("web:a", lambda n: "sure?", send)
    for moved in (card, second):
        moved.shown_in = "web:lead"
        moved.shown_as = f"member a: {moved.question}"

    assert broker.pending("web:lead") == [card, second]
    assert broker.pending("web:a") == []
    assert broker.resolve("web:a", "yes 1") is False
    assert broker.answer_card("web:a", "member a: ok?", "yes") is False
    assert broker.answer_card("web:lead", "ok?", "yes") is False
    # Taking the call back stays with the thread that made it.
    assert broker.withdraw(1, "web:lead") is False

    assert broker.resolve("web:lead", "yes 1") is True
    assert broker.answer_card("web:lead", "member a: sure?", "yes") is True
    assert await card.future == Answer(Approval.ONCE)
    assert await second.future == Answer(Approval.ONCE)


async def test_approvals_command_says_where_a_card_shown_elsewhere_is_answered() -> (
    None
):
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    broker = ApprovalBroker()
    card = await broker.park("web:a", lambda n: "Run it?", send)
    card.shown_in = "web:lead"
    owner = Message(channel="web", sender="owner", thread_key="web:main", text="")
    out = await approvals_command(broker)("", owner)
    assert "#1 web:a (answer in web:lead) · 0m · Run it?" in out


async def holding(card: Card) -> None:
    card.notice = "tripped"


async def test_a_held_card_takes_no_answer_but_can_be_withdrawn() -> None:
    broker = ApprovalBroker()
    card = await broker.park("web:a", lambda n: "ok?", holding)
    assert card.held
    assert broker.pending("web:a") == [] and broker.open_cards() == [card]
    assert broker.answer(card.id, "yes") is False
    assert broker.resolve("web:a", "yes 1") is False
    assert broker.answer_card("web:a", "ok?", "yes") is False
    assert not card.future.done()
    assert broker.withdraw(card.id, "web:a") is True
    assert await card.future is Settled.WITHDRAWN


async def test_a_held_card_expires() -> None:
    broker = ApprovalBroker(expiry=0.01)
    card = await broker.park("web:a", lambda n: "ok?", holding)
    assert await asyncio.wait_for(card.future, 1) is Settled.EXPIRED
    assert card.held


async def test_a_released_card_is_answerable_for_the_whole_time_again() -> None:
    broker = ApprovalBroker()
    card = await broker.park("web:a", lambda n: "ok?", holding)
    old = card.timer
    assert old is not None
    broker.release(card)
    assert old.cancelled()
    assert card.timer is not None and card.timer.when() >= old.when()
    assert not card.timer.cancelled()
    assert broker.pending("web:a") == [card] and not card.held
    assert broker.answer(card.id, "yes") is True
    assert await card.future == Answer(Approval.ONCE)
