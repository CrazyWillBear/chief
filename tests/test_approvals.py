"""Approval broker: numbered cards, first answer wins, expiry, withdraw."""

import asyncio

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
    assert broker.resolve("cli:t", " YES ") is True
    assert await task is Approval.ONCE


async def test_always_answer_is_carried_through() -> None:
    broker = ApprovalBroker()
    task = asking(broker)
    await asyncio.sleep(0.01)
    assert broker.resolve("cli:t", "always") is True
    assert await task is Approval.ALWAYS


async def test_any_non_yes_answer_denies() -> None:
    broker = ApprovalBroker()
    task = asking(broker)
    await asyncio.sleep(0.01)
    assert broker.resolve("cli:t", "hmm let me think") is True
    assert await task is Approval.DENY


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
    assert broker.resolve("cli:other", "yes") is False
    assert broker.resolve("cli:t", "yes") is True
    assert await task is Approval.ONCE


async def test_park_returns_a_numbered_card_and_answer_by_id_resolves_it() -> None:
    broker = ApprovalBroker()
    card = await broker.park("cli:t", lambda n: f"ok #{n}?", send)
    assert card.id == 1
    assert card.question == "ok #1?"
    assert broker.answer(1, "no", "not now") is True
    assert broker.answer(1, "yes") is False  # first answer wins
    assert await card.future == Answer(Approval.DENY, "not now")


async def test_resolve_by_thread_answers_the_newest_card() -> None:
    broker = ApprovalBroker()
    first = await broker.park("cli:t", lambda n: "a", send)
    second = await broker.park("cli:t", lambda n: "b", send)
    assert broker.resolve("cli:t", "yes") is True
    assert await second.future == Answer(Approval.ONCE)
    assert broker.pending("cli:t") == [first]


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
