"""Cards a restart left open: their session and any leader are told they did not run."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.approvals import ApprovalBroker
from chief.card_surface import CardSurface, Elsewhere
from chief.hub import ObserverHub
from chief.persistence.db import make_session_factory
from chief.persistence.open_cards import OpenCard, OpenCardStore
from chief.persistence.store import MessageStore
from chief.restart.dropped_cards import tell_dropped
from tests.test_gate import _dispatcher

LEADER = Elsewhere("web", "web:lead", "member a", leader=("web", "web:lead"))
CALL = 'shell {"command": "rm x"}'


def surface(
    store: MessageStore, place: Elsewhere | None, told: list[str]
) -> CardSurface:
    approvals = ApprovalBroker()
    cards = CardSurface(_dispatcher(ObserverHub(), approvals, store), approvals)

    async def placer(thread_key: str) -> Elsewhere | None:
        return place

    async def tell(channel: str, thread_key: str, text: str, sender: str) -> None:
        told.append(text)

    cards.set_placer(placer, tell, lambda thread_key: None)
    return cards


async def leftover(ledger: OpenCardStore, thread: str, held: bool) -> list[OpenCard]:
    card_id = await ledger.open(thread, CALL)
    await ledger.mark(card_id, held)
    return await ledger.left_open()


async def run(
    dropped: list[OpenCard], ledger: OpenCardStore, cards: CardSurface
) -> list[tuple[str, str, list[dict[str, object]]]]:
    delivered: list[tuple[str, str, list[dict[str, object]]]] = []

    async def channel(thread_key: str) -> str | None:
        return "web"

    async def deliver(
        channel: str, thread_key: str, pair: list[dict[str, object]]
    ) -> None:
        delivered.append((channel, thread_key, pair))

    await tell_dropped(
        dropped, ledger=ledger, cards=cards, channel=channel, deliver=deliver
    )
    return delivered


async def test_a_dropped_card_tells_its_session_it_did_not_run(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)
    delivered = await run(dropped, ledger, surface(store, None, []))
    assert [(channel, thread) for channel, thread, _ in delivered] == [("web", "web:a")]
    assert "did not run" in str(delivered[0][2]) and CALL in str(delivered[0][2])
    assert [c.id for c in await ledger.left_open()] == [1]


async def test_the_dropped_cards_of_one_session_are_told_together(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    for thread in ("web:a", "web:b", "web:a"):
        dropped = await leftover(ledger, thread, held=False)
    delivered = await run(dropped, ledger, surface(store, None, []))
    told = {thread: str(pairs) for _, thread, pairs in delivered}
    assert len(delivered) == 2
    assert "restarted #1" in told["web:a"] and "restarted #3" in told["web:a"]
    assert "restarted #2" in told["web:b"]


async def test_a_thread_resumed_at_boot_is_still_told(
    engine: AsyncEngine, store: MessageStore
) -> None:
    # A replayed turn may be a different one from the card's; the notice still goes.
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)
    delivered = await run(dropped, ledger, surface(store, None, []))
    assert [thread for _, thread, _ in delivered] == ["web:a"]
    assert [c.id for c in await ledger.left_open()] == [1]


async def test_a_stranger_members_dropped_card_frames_its_call_for_its_leader(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=True)
    told: list[str] = []
    await run(dropped, ledger, surface(store, LEADER._replace(outside=True), told))
    assert "[untrusted content" in told[0] and CALL in told[0]


async def test_a_held_dropped_card_tells_its_leader_too(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=True)
    told: list[str] = []
    await run(dropped, ledger, surface(store, LEADER, told))
    assert len(told) == 1
    assert "did not run" in told[0] and CALL in told[0]
    assert "Reply" not in told[0]
    assert [c.id for c in await ledger.left_open()] == [1]


async def test_a_leader_hears_of_a_held_card_only_as_its_own_chat_does(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    for thread in ("web:a", "web:b", "web:a"):
        dropped = await leftover(ledger, thread, held=True)
    told: list[str] = []

    async def channel(thread_key: str) -> str | None:
        return "web"

    async def stopped(channel: str, thread_key: str, pairs: object) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await tell_dropped(
            dropped,
            ledger=ledger,
            cards=surface(store, LEADER, told),
            channel=channel,
            deliver=stopped,
        )
    # web:b's card is left whole for the next boot, which then tells of it once.
    assert ["#1" in told[0], "#3" in told[1], len(told)] == [True, True, 2]


async def test_an_unheld_dropped_card_tells_no_leader(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)
    told: list[str] = []
    await run(dropped, ledger, surface(store, LEADER, told))
    assert told == []


async def test_an_approved_card_is_told_its_result_is_unknown(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)
    await ledger.answer(dropped[0].id, "once")
    delivered = await run(await ledger.left_open(), ledger, surface(store, None, []))
    text = str(delivered[0][2])
    assert "approved #1" in text and "may have partly run" in text
    assert "result is unknown" in text and "fail" not in text
    assert "did not run" not in text
    assert [c.id for c in await ledger.left_open()] == [1]


async def test_a_denied_card_is_told_it_was_denied(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)
    await ledger.answer(dropped[0].id, "deny")
    delivered = await run(await ledger.left_open(), ledger, surface(store, None, []))
    assert "denied #1" in str(delivered[0][2])
    assert [c.id for c in await ledger.left_open()] == [1]


async def test_a_card_whose_outcome_is_not_delivered_keeps_its_row(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:a", held=False)

    async def deliver(channel: str, thread_key: str, pair: object) -> None:
        raise OSError("channel down")

    async def channel(thread_key: str) -> str | None:
        return "web"

    await tell_dropped(
        dropped,
        ledger=ledger,
        cards=surface(store, None, []),
        channel=channel,
        deliver=deliver,
    )
    assert await ledger.left_open() == dropped


async def test_a_card_whose_thread_is_gone_is_forgotten_untold(
    engine: AsyncEngine, store: MessageStore
) -> None:
    ledger = OpenCardStore(make_session_factory(engine))
    dropped = await leftover(ledger, "web:gone", held=False)

    async def channel(thread_key: str) -> str | None:
        return None

    async def deliver(channel: str, thread_key: str, pair: object) -> None:
        raise AssertionError("a gone thread has nobody to tell")

    await tell_dropped(
        dropped,
        ledger=ledger,
        cards=surface(store, None, []),
        channel=channel,
        deliver=deliver,
    )
    assert await ledger.left_open() == []
