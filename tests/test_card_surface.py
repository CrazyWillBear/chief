"""Where a card shows: its own thread, or the one the placer names."""

import asyncio
from functools import partial

import pytest

from chief.approvals import Answer, Approval, ApprovalBroker, Card
from chief.card_surface import CardSurface, Elsewhere, card_pointer
from chief.hub import Frame, ObserverHub
from chief.peers.envelope import CHIEF
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.tools import ToolContext
from tests.fakes import CapturingAdapter
from tests.test_gate import _dispatcher

PHONE = "+15550000001"
STRANGER = "+15559990000"
MEMBER = ToolContext("web:a", "web")


def led(channel: str, leader: str) -> Elsewhere:
    """Where member ``a``'s cards show when its leader has no proxy."""
    return Elsewhere(channel, leader, "member a", leader=(channel, leader))


LEAD = led("web", "web:lead")


def drain(frames: asyncio.Queue[Frame]) -> list[tuple[str, str]]:
    """Each waiting frame's type and what it shows (or the verdict)."""
    seen = []
    while not frames.empty():
        frame = frames.get_nowait()
        seen.append((frame["type"], frame.get("question") or frame["verdict"]))
    return seen


class Rig:
    """A real broker, hub and dispatcher; the test says where cards go."""

    def __init__(self, store: MessageStore) -> None:
        self.approvals = ApprovalBroker()
        self.hub = ObserverHub()
        dispatcher = _dispatcher(self.hub, self.approvals, store)
        self.device = CapturingAdapter("imessage")
        self.web = CapturingAdapter("web")
        dispatcher.register(self.device)
        dispatcher.register(self.web)
        self.cards = CardSurface(
            dispatcher,
            self.approvals,
            partial(owner_audience, owner_handles=(PHONE,)),
            card_pointer(dispatcher, ("imessage", PHONE)),
        )
        self.place: Elsewhere | None = None
        self.told: list[tuple[str, str, str]] = []
        self.senders: list[str] = []
        self.changed: list[str] = []
        self.cards.set_placer(self.placer, self.tell, self.changed.append)

    async def placer(self, thread_key: str) -> Elsewhere | None:
        return self.place

    async def tell(self, channel: str, thread_key: str, text: str, sender: str) -> None:
        self.told.append((channel, thread_key, text))
        self.senders.append(sender)

    async def park(self, question: str = "ok?", notice: str = "") -> Card:
        return await self.approvals.park(
            MEMBER.thread_key, lambda n: question, self.cards.sender(MEMBER, notice)
        )


@pytest.fixture
def rig(store: MessageStore) -> Rig:
    return Rig(store)


async def test_a_placed_card_reaches_a_web_leader_and_nobody_else(rig: Rig) -> None:
    rig.place = led("web", "web:lead")
    lead, member = rig.hub.listen("web:lead"), rig.hub.listen("web:a")

    card = await rig.park()

    assert drain(lead) == [("approval", "member a: ok?")]
    assert "approval" not in dict(drain(member))
    assert rig.web.sent == rig.device.sent == []
    assert (card.thread_key, card.shown_in) == ("web:a", "web:lead")
    rig.cards.closed(card, "once")
    assert drain(lead) == [("approval_resolved", "once")]


async def test_main_hears_of_every_card_that_closes(rig: Rig) -> None:
    main, own = rig.hub.listen("web:main"), rig.hub.listen("web:a")
    card = await rig.park()
    drain(own)
    rig.cards.closed(card, "once")
    assert drain(main) == drain(own) == [("approval_resolved", "once")]


async def test_a_placed_card_is_sent_to_an_imessage_leader(rig: Rig) -> None:
    rig.place = led("imessage", PHONE)
    await rig.park()
    assert rig.device.sent == [(PHONE, "member a: ok?")]
    assert rig.approvals.answer_card(PHONE, "member a: ok?", "yes")


async def test_a_refresh_moves_a_card_and_repeats_nothing(rig: Rig) -> None:
    rig.place = led("web", "web:lead")
    lead, own = rig.hub.listen("web:lead"), rig.hub.listen("web:a")
    await rig.park()
    drain(lead), drain(own)

    await rig.cards.refresh()
    assert drain(lead) == drain(own) == []

    rig.place = led("imessage", PHONE)
    await rig.cards.refresh()
    assert [kind for kind, _ in drain(lead)] == ["approval_resolved"]
    assert rig.device.sent == [(PHONE, "member a: ok?")]

    rig.place = None
    await rig.cards.refresh()
    assert drain(own) == [("approval", "ok?")]
    assert rig.approvals.resolve(PHONE, "yes 1") is False
    assert rig.approvals.resolve("web:a", "yes 1") is True


async def test_a_card_answered_while_being_placed_is_not_shown_again(rig: Rig) -> None:
    card = await rig.park()
    lead = rig.hub.listen("web:lead")

    async def answered_meanwhile(thread_key: str) -> Elsewhere:
        rig.approvals.answer(card.id, "yes")
        return led("web", "web:lead")

    rig.cards.set_placer(answered_meanwhile, rig.tell, rig.changed.append)
    await rig.cards.refresh()
    assert drain(lead) == []
    assert await card.future == Answer(Approval.ONCE)


async def test_a_failed_send_does_not_stop_the_other_cards(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    await rig.park("first?")
    await rig.park("second?")
    sent: list[str] = []

    async def send(thread_key: str, text: str) -> None:
        if "first?" in text:
            raise RuntimeError("Messages is down")
        sent.append(text)

    rig.device.send = send  # type: ignore[method-assign]
    rig.place = led("imessage", PHONE)
    await rig.cards.refresh()
    assert sent == ["member a: second?"]
    assert "card #1" in caplog.text
    assert rig.approvals.resolve(PHONE, "yes 1") is True


async def test_a_card_placed_with_a_stranger_sends_the_owner_a_pointer(
    rig: Rig,
) -> None:
    rig.place = led("imessage", STRANGER)
    await rig.park()
    [(thread, text)] = rig.device.sent
    assert thread == PHONE
    assert STRANGER in text and "ok?" not in text


async def test_a_stranger_members_held_call_is_framed_for_its_leader(rig: Rig) -> None:
    rig.place = LEAD._replace(outside=True)
    await rig.park(notice="call: gray\nwhy: leak")
    [(_, _, text)] = rig.told
    assert "[untrusted content" in text and "why: leak" in text
    # Sent as the member, so the leader's turn over it is not charged to the squad.
    assert rig.senders == ["web:a (gated call #1)"]


async def test_a_held_call_reaches_the_leader_agent_and_not_the_owner(rig: Rig) -> None:
    rig.place = LEAD
    lead, own = rig.hub.listen("web:lead"), rig.hub.listen("web:a")
    card = await rig.park(notice="call: gray\nwhy: leak")
    assert card.held
    assert drain(lead) == drain(own) == [] and rig.device.sent == []
    [(channel, thread, text)] = rig.told
    assert (channel, thread) == ("web", "web:lead")
    assert "#1" in text and "web:a" in text and "why: leak" in text
    assert rig.senders == [CHIEF]
    assert card.told_leader == "web:lead"

    await rig.cards.refresh()
    assert len(rig.told) == 1 and drain(lead) == []


async def test_a_card_answered_while_its_hold_is_released_is_not_shown(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.place = LEAD
    own = rig.hub.listen("web:a")
    card = await rig.park(notice="why: leak")
    assert card.held
    rig.place = None  # the leader is gone, so the owner is asked

    async def answer_during_release(_card: Card) -> None:
        assert rig.approvals.answer(card.id, "yes")  # the owner answers here

    monkeypatch.setattr(rig.approvals, "record", answer_during_release)
    await rig.cards.refresh()
    assert card.future.done()
    assert "approval" not in dict(drain(own))


async def test_escalating_shows_the_owner_one_card_with_the_note(rig: Rig) -> None:
    rig.place = LEAD
    lead = rig.hub.listen("web:lead")
    card = await rig.park(notice="why: leak")
    assert await rig.cards.escalate(card, "it is fine") is True
    shown = "member a: ok?\nleader's note: it is fine"
    assert drain(lead) == [("approval", shown)]
    assert await rig.cards.escalate(card, "") is False
    assert drain(lead) == []
    assert rig.approvals.resolve("web:lead", "yes 1") is True


async def test_a_failed_escalation_leaves_the_call_held_to_try_again(rig: Rig) -> None:
    rig.place = led("imessage", PHONE)
    lead = rig.hub.listen(PHONE)
    card = await rig.park(notice="why: leak")
    working = rig.device.send

    async def broken(thread_key: str, text: str) -> None:
        raise RuntimeError("Messages is down")

    rig.device.send = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="Messages is down"):
        await rig.cards.escalate(card, "first note")
    assert (card.notice, card.question) == ("why: leak", "ok?")
    assert [kind for kind, _ in drain(lead)] == ["approval", "approval_resolved"]
    assert rig.approvals.resolve(PHONE, "yes 1") is False
    await rig.cards.refresh()
    assert len(rig.told) == 1

    rig.device.send = working  # type: ignore[method-assign]
    assert await rig.cards.escalate(card, "second note") is True
    assert rig.device.sent == [(PHONE, "member a: ok?\nleader's note: second note")]
    assert rig.approvals.resolve(PHONE, "yes 1") is True


async def test_an_answer_during_a_failing_escalation_stands(rig: Rig) -> None:
    rig.place = led("imessage", PHONE)
    lead = rig.hub.listen(PHONE)
    card = await rig.park(notice="why: leak")

    async def answered_then_broken(thread_key: str, text: str) -> None:
        rig.approvals.answer(card.id, "yes")
        raise RuntimeError("Messages is down")

    rig.device.send = answered_then_broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="Messages is down"):
        await rig.cards.escalate(card, "")
    assert await card.future == Answer(Approval.ONCE)
    assert not card.held
    assert [kind for kind, _ in drain(lead)] == ["approval"]


async def test_a_closed_held_call_can_not_be_escalated(rig: Rig) -> None:
    rig.place = LEAD
    card = await rig.park(notice="why: leak")
    rig.approvals.withdraw(card.id, "web:a")
    assert await rig.cards.escalate(card, "") is False


async def test_a_held_call_becomes_a_card_in_a_thread_that_left(rig: Rig) -> None:
    rig.place = LEAD
    lead, own = rig.hub.listen("web:lead"), rig.hub.listen("web:a")
    card = await rig.park(notice="why: leak")
    rig.place = None
    await rig.cards.refresh()
    assert not card.held
    assert drain(own) == [("approval", "ok?")] and drain(lead) == []
    assert rig.approvals.resolve("web:a", "yes 1") is True


async def test_with_no_leader_to_tell_the_owner_is_asked_at_once(rig: Rig) -> None:
    own = rig.hub.listen("web:a")
    card = await rig.park(notice="why: leak")
    assert not card.held and rig.told == []
    assert drain(own) == [("approval", "ok?")]


async def test_a_new_leader_hears_of_a_held_call_once(rig: Rig) -> None:
    rig.place = LEAD
    card = await rig.park(notice="why: leak")
    rig.place = led("web", "web:b")
    await rig.cards.refresh()
    await rig.cards.refresh()
    assert [thread for _, thread, _ in rig.told] == ["web:lead", "web:b"]
    assert card.held
    assert card.told_leader == "web:b"


async def test_the_leader_is_told_when_a_held_call_lapses(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.place = LEAD
    card = await rig.park(notice="why: leak")
    await rig.cards.lapsed(card)
    assert "#1" in rig.told[1][2] and "expired" in rig.told[1][2]

    async def broken(channel: str, thread_key: str, text: str, sender: str) -> None:
        raise RuntimeError("database is gone")

    rig.cards.set_placer(rig.placer, broken, rig.changed.append)
    await rig.cards.lapsed(card)
    assert "held call #1" in caplog.text


async def test_a_call_from_a_session_nobody_leads_is_never_held(rig: Rig) -> None:
    rig.place = Elsewhere("imessage", PHONE, "session lead")
    card = await rig.park(notice="write_file: risky")
    assert not card.held
    assert rig.told == []
    assert rig.device.sent == [(PHONE, "session lead: ok?")]


async def test_a_leader_escalates_a_members_call_into_its_proxys_thread(
    rig: Rig,
) -> None:
    rig.place = Elsewhere("imessage", PHONE, "member a", leader=("web", "web:lead"))
    card = await rig.park(notice="write_file: risky")
    assert card.held
    assert [(channel, thread) for channel, thread, _ in rig.told] == [
        ("web", "web:lead")
    ]
    assert rig.device.sent == []

    assert await rig.cards.escalate(card, "")
    assert rig.device.sent == [(PHONE, "member a: ok?")]
    assert card.shown_in == PHONE

    held = await rig.park("again?", notice="write_file: risky")
    await rig.cards.lapsed(held)
    assert rig.told[-1][:2] == ("web", "web:lead")


async def test_a_card_tells_the_page_of_its_thread_when_shown_and_answered(
    rig: Rig,
) -> None:
    rig.place = led("web", "web:lead")
    card = await rig.park()
    assert rig.changed == ["web:a"]
    assert rig.approvals.answer(card.id, "once")
    # The card's done callbacks run on the next turn of the loop.
    await asyncio.sleep(0)
    assert rig.changed == ["web:a", "web:a"]


async def test_a_held_card_withdrawn_tells_the_page_of_its_thread(rig: Rig) -> None:
    rig.place = LEAD
    card = await rig.park(notice="why: leak")
    assert rig.changed == ["web:a"]
    assert rig.approvals.withdraw(card.id, card.thread_key)
    await asyncio.sleep(0)
    assert rig.changed == ["web:a", "web:a"]


async def test_a_held_card_tells_the_page_of_its_thread(rig: Rig) -> None:
    rig.place = LEAD
    await rig.park(notice="why: leak")
    assert rig.changed == ["web:a"]
