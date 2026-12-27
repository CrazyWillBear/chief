"""Approval broker: numbered cards, first answer wins, expiry, withdraw."""

import asyncio
import random

import pytest

from chief.approvals import (
    PENDING_EXPIRY_SECONDS,
    Answer,
    Approval,
    ApprovalBroker,
    Card,
    Settled,
    parse_answer,
)


async def send(card: Card) -> None:
    pass


def test_parse_answer_maps_verdicts() -> None:
    assert parse_answer(" YES ") is Approval.ONCE
    assert parse_answer("always allow") is Approval.ALWAYS
    assert parse_answer("a") is Approval.ALWAYS
    assert parse_answer("hmm let me think") is Approval.DENY


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        (" YES 1 ", Approval.ONCE),
        ("always 1", Approval.ALWAYS),
        ("no 1", Approval.DENY),
    ],
)
async def test_ask_returns_the_owners_verdict(text: str, verdict: Approval) -> None:
    # The owner can be quicker than the channel: the answer lands while the card
    # is still being sent, before ``ask`` starts to wait.
    broker = ApprovalBroker()

    async def answered_mid_send(card: Card) -> None:
        assert broker.resolve("cli:t", text) is True
        assert broker.resolve("cli:t", "always 1") is False  # the first one wins

    assert await broker.ask("cli:t", "ok?", answered_mid_send) is verdict
    assert broker.pending("cli:t") == []


async def test_a_burst_of_cards_each_gets_its_own_answer() -> None:
    broker = ApprovalBroker()
    threads = [f"cli:{n % 3}" for n in range(12)]
    asks = [
        asyncio.create_task(broker.ask(thread, lambda n: f"ok #{n}?", send))
        for thread in threads
    ]
    while len(broker.open_cards()) < len(asks):
        await asyncio.sleep(0)
    words = ["yes", "no", "always"]
    for card in random.Random(7).sample(broker.open_cards(), len(asks)):
        assert broker.resolve(card.thread_key, f"{words[card.id % 3]} {card.id}")
    verdicts = [Approval.ONCE, Approval.DENY, Approval.ALWAYS]
    # Cards are numbered from 1 in the order they were asked.
    expected = [verdicts[n % 3] for n in range(1, 13)]
    assert await asyncio.gather(*asks) == expected
    assert broker.open_cards() == []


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
    assert broker.resolve("cli:t", "yes 1") is False  # too late to approve it


@pytest.mark.parametrize("sent", [False, True], ids=["mid-send", "waiting"])
async def test_a_cancelled_ask_leaves_no_card_behind(sent: bool) -> None:
    broker = ApprovalBroker()
    sending = asyncio.Event()

    async def slow(card: Card) -> None:
        sending.set()
        if not sent:
            await asyncio.Event().wait()

    task = asyncio.create_task(broker.ask("cli:t", "ok?", slow))
    await sending.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.pending("cli:t") == []
    assert broker.resolve("cli:t", "yes 1") is False


async def test_park_returns_a_numbered_card_and_answer_by_id_resolves_it() -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: f"ok #{n}?", send)
    assert card.id == 1
    assert card.question == "ok #1?"
    assert broker.answer(1, "no", "not now") is True
    assert broker.answer(1, "yes") is False  # first answer wins
    assert await card.future == Answer(Approval.DENY, "not now")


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
