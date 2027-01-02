"""Approval broker: numbered cards, first answer wins, expiry, withdraw."""

import asyncio
import random

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.approval_answers import parse_answer
from chief.approvals import (
    PENDING_EXPIRY_SECONDS,
    Answer,
    Approval,
    ApprovalBroker,
    Card,
    MemoryLedger,
    Settled,
)
from chief.gate_policy import GatePolicy
from chief.persistence.db import make_session_factory
from chief.persistence.open_cards import OpenCardStore


async def send(card: Card) -> None:
    pass


async def next_card(broker: ApprovalBroker) -> Card:
    """Wait for the card a blocked ask opens, once its row is saved."""
    async with asyncio.timeout(5):
        while not broker.open_cards():
            await asyncio.sleep(0)
    return broker.open_cards()[0]


def test_parse_answer_maps_verdicts() -> None:
    assert parse_answer(" YES ") is Approval.ONCE
    assert parse_answer("always allow") is Approval.HERE
    assert parse_answer("a") is Approval.HERE
    assert parse_answer("always everywhere") is Approval.EVERYWHERE
    assert parse_answer("here") is Approval.DENY
    assert parse_answer("hmm let me think") is Approval.DENY


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        (" YES 1 ", Approval.ONCE),
        ("always 1", Approval.HERE),
        ("always here 1", Approval.HERE),
        ("always everywhere 1", Approval.EVERYWHERE),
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
    verdicts = [Approval.ONCE, Approval.DENY, Approval.HERE]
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
    [("yes 1", Approval.ONCE), ("always #1", Approval.HERE), ("NO 1", Approval.DENY)],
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
        ("always", Answer(Approval.HERE)),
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


async def test_drop_withdraws_the_open_cards_of_one_thread_only() -> None:
    broker = ApprovalBroker()
    gone = await broker.park("cli:gone", lambda n: "ok?", send)
    kept = await broker.park("cli:t", lambda n: "ok?", send)

    broker.drop("cli:gone")

    assert gone.future.result() is Settled.WITHDRAWN
    assert broker.resolve("cli:gone", "yes 1") is False  # a late answer saves nothing
    assert broker.pending("cli:t") == [kept]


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
    command = approvals_command(broker, GatePolicy(), no_page)
    owner = Message(channel="web", sender="owner", thread_key="web:a", text="")
    assert await command("", owner) == "no approvals waiting"
    card = await broker.park("web:my-portfolio", lambda n: f"Run trade #{n}?\nx", send)
    card.opened -= 2 * 3600 + 5 * 60
    await broker.park("imessage:+1", lambda n: "Send it?", send)
    out = await command("", owner)
    assert "#1 web:my-portfolio · 2h 5m · Run trade #1?" in out
    assert "#2 imessage:+1 · 0m · Send it?" in out
    how, main = out.splitlines()[-1].split(", or ")
    assert "yes N" in how and "in Main" in main, "it says how to answer"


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
    owner = Message(channel="web", sender="owner", thread_key="web:a", text="")
    out = await approvals_command(broker, GatePolicy(), no_page)("", owner)
    assert "#1 web:a (answer in web:lead) · 0m · Run it?" in out


async def test_saved_shell_rules_are_listed_only_by_approvals_rules() -> None:
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    policy = GatePolicy(
        approved={"shell: curl", "shell: uv run", "shell: git push", "web_search"}
    )
    owner = Message(channel="web", sender="owner", thread_key="web:main", text="")
    command = approvals_command(ApprovalBroker(), policy, no_page)
    assert await command("", owner) == "no approvals waiting"

    out = await command("rules", owner)
    assert "  shell: curl — broad: covers every `curl` command" in out
    assert "  shell: uv run — broad: covers every `uv run` command" in out
    assert "  shell: git push\n" in out, "a named subcommand is not broad"
    assert "web_search" not in out, "only shell rules are listed"
    assert "gate.approved in config.yaml" in out, "it says how to remove one"
    assert await command("rules", owner) == out


async def test_approvals_rules_says_when_there_are_no_saved_shell_rules() -> None:
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    owner = Message(channel="web", sender="owner", thread_key="web:main", text="")
    command = approvals_command(ApprovalBroker(), GatePolicy(), no_page)
    assert await command("rules", owner) == "no saved shell rules"


async def test_approvals_in_main_shows_every_card_the_owner_can_answer() -> None:
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    broker = ApprovalBroker()
    shown: list[tuple[str, dict[str, object]]] = []
    command = approvals_command(
        broker, GatePolicy(), lambda thread, frame: shown.append((thread, frame))
    )
    main = Message(channel="web", sender="owner", thread_key="web:main", text="")
    assert await command("", main) == "no approvals waiting"
    await broker.park("web:main", lambda n: "mine?", send)
    moved = await broker.park("web:a", lambda n: "theirs?", send)
    moved.shown_in, moved.shown_as = "web:lead", "member a: theirs?"
    await broker.park("web:b", lambda n: "held?", holding)

    assert await command("", main) == "approvals waiting: 2"
    assert [thread for thread, _ in shown] == ["web:main", "web:main"]
    assert [
        (f["type"], f["thread"], f["from"], f["id"], f["question"]) for _, f in shown
    ] == [
        ("approval", "web:main", "web:main", 1, "mine?"),
        ("approval", "web:main", "web:a", 2, "member a: theirs?"),
    ]


async def test_approvals_outside_mains_web_page_only_lists() -> None:
    from chief.adapters.base import Message
    from chief.approvals_command import approvals_command

    broker = ApprovalBroker()
    await broker.park("web:a", lambda n: "ok?", send)
    command = approvals_command(broker, GatePolicy(), no_page)
    for channel, thread in (("web", "web:a"), ("imessage", "+1"), ("cli", "web:main")):
        message = Message(channel, "owner", thread, "")
        assert "#1 web:a" in await command("", message)


def no_page(thread: str, frame: dict[str, object]) -> None:
    raise AssertionError(f"no card belongs on {thread}'s page")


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
    await broker.release(card)
    assert old.cancelled()
    assert card.timer is not None and card.timer.when() >= old.when()
    assert not card.timer.cancelled()
    assert broker.pending("web:a") == [card] and not card.held
    assert broker.answer(card.id, "yes") is True
    assert await card.future == Answer(Approval.ONCE)


async def test_card_numbers_go_on_after_a_restart(engine: AsyncEngine) -> None:
    first = await ApprovalBroker(
        ledger=OpenCardStore(make_session_factory(engine))
    ).park("web:a", lambda n: "ok?", send)
    second = await ApprovalBroker(
        ledger=OpenCardStore(make_session_factory(engine))
    ).park("web:a", lambda n: "ok?", send)
    assert second.id > first.id


async def test_a_held_card_is_recorded_as_held_until_released(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    card = await broker.park("web:a", lambda n: "ok?", send)
    card.notice = "tripped"
    await broker.record(card)
    assert [c.held for c in await store.left_open()] == [True]
    await broker.release(card)
    assert [c.held for c in await store.left_open()] == [False]


async def test_an_answered_card_leaves_the_ledger_once_finished(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    card = await broker.park("web:a", lambda n: "ok?", send)
    assert broker.answer(card.id, "yes")
    await card.future
    await broker.keep(card.id, Approval.ONCE)
    assert [c.answer for c in await store.left_open()] == ["once"]
    await broker.finish(card.id)
    assert await store.left_open() == []


async def test_a_card_cancelled_by_a_stop_keeps_its_ledger_row(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    card = await broker.park("web:a", lambda n: "ok?", send, call="shell ls")

    async def wait_for_card() -> None:
        await card.future

    async def stop_slowly() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.05)  # a task still finishing as the loop stops

    waiting = asyncio.create_task(wait_for_card())
    stopping = asyncio.create_task(stop_slowly())
    await asyncio.sleep(0)
    broker.begin_stop()
    waiting.cancel()
    stopping.cancel()
    await asyncio.gather(waiting, stopping, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert card.future.cancelled()
    assert [c.id for c in await store.left_open()] == [card.id]


async def test_a_blocked_ask_cancelled_with_no_stop_leaves_no_row(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    asking = asyncio.create_task(broker.ask("web:a", "ok?", send, call="shell ls"))
    await next_card(broker)
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert await store.left_open() == []


async def test_a_blocked_ask_cancelled_by_a_stop_keeps_its_ledger_row(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    asking = asyncio.create_task(broker.ask("web:a", "ok?", send, call="shell ls"))
    await next_card(broker)
    broker.begin_stop()
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert [c.call for c in await store.left_open()] == ["shell ls"]


async def test_a_card_that_could_not_be_sent_leaves_the_ledger(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)

    async def broken(card: Card) -> None:
        raise OSError("surface is down")

    with pytest.raises(OSError):
        await broker.park("web:a", lambda n: "ok?", broken, call="shell ls")
    assert await store.left_open() == []


class _BrokenOpens(MemoryLedger):
    async def open(self, thread_key: str, call: str) -> int:
        raise OSError("disk full")


class _BrokenMarks(MemoryLedger):
    async def mark(self, card_id: int, held: bool) -> None:
        raise OSError("disk full")


async def test_a_card_whose_ledger_row_cannot_be_written_is_not_opened() -> None:
    broker = ApprovalBroker(ledger=_BrokenOpens())
    with pytest.raises(OSError):
        await broker.park("web:a", lambda n: "ok?", send)
    assert broker.open_cards() == []


async def test_a_held_card_still_releases_when_its_ledger_mark_fails() -> None:
    broker = ApprovalBroker(ledger=_BrokenMarks())
    card = await broker.park("web:a", lambda n: "ok?", holding)
    await broker.release(card)
    assert not card.held
    assert broker.pending("web:a") == [card]


async def test_an_answer_after_a_stop_begins_is_refused_and_the_call_does_not_run(
    engine: AsyncEngine,
) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    card = await broker.park("web:a", lambda _id: "ok?", send, call="shell ls")
    broker.begin_stop()
    assert broker.resolve("web:a", "yes 1") is True  # consumed: no turn starts
    assert not card.future.done()  # so the call never runs
    assert broker.take_refused() == [card.id]
    assert broker.take_refused() == []
    assert [c.id for c in await store.left_open()] == [card.id]


class _BrokenAnswers(MemoryLedger):
    async def answer(self, card_id: int, verdict: str) -> None:
        raise OSError("disk full")


async def test_an_answer_that_cannot_be_saved_is_not_kept(engine: AsyncEngine) -> None:
    broker = ApprovalBroker(ledger=_BrokenAnswers())
    card = await broker.park("web:a", lambda n: "ok?", send)
    assert broker.answer(card.id, "yes")
    with pytest.raises(OSError):
        await broker.keep(card.id, Approval.ONCE)


async def test_an_answered_blocked_ask_leaves_no_row(engine: AsyncEngine) -> None:
    store = OpenCardStore(make_session_factory(engine))
    broker = ApprovalBroker(ledger=store)
    asking = asyncio.create_task(broker.ask("web:a", "ok?", send, call="shell ls"))
    card = await next_card(broker)
    broker.answer(card.id, "yes")
    assert await asking is Approval.ONCE
    assert await store.left_open() == []
