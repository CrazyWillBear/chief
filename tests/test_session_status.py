"""The one status each chat shows, its reason, and when a change is pushed."""

import asyncio
from typing import Any

import pytest

from chief.approvals import Card
from chief.persistence.squads import Squad
from chief.session_status import (
    ERROR,
    IDLE,
    NEEDS_YOU,
    REASON_MAX,
    STOPPED,
    WAITING,
    WORKING,
    Board,
    SessionStatuses,
    cut_line,
    status_of,
)

LEAD, MEMBER = "web:lead", "web:member"


async def _set_error(_thread: str, _text: str | None) -> None:
    return None


def _card(thread: str, *, shown_in: str | None = None, held: bool = False) -> Card:
    future = asyncio.get_running_loop().create_future()
    card = Card(7, thread, "Run it?", future, call="shell")
    if shown_in is not None:
        card.shown_in = shown_in
    if held:
        card.notice = "the leader is told"
    return card


def _squad(*, stopped: bool = False) -> Squad:
    return Squad(1, "crew", LEAD, False, "k", members={MEMBER: False}, stopped=stopped)


def _board(
    *,
    squads: list[Squad] | None = None,
    cards: list[Card] | None = None,
    busy: frozenset[str] = frozenset(),
    subagents: frozenset[str] = frozenset(),
    held: dict[str, list[str]] | None = None,
) -> Board:
    return Board(squads or [], cards or [], busy, subagents, held or {})


async def test_an_idle_chat_with_nothing_going_on_is_idle() -> None:
    assert status_of("web:a", _board(), None) == (IDLE, "")


async def test_needs_you_beats_error_working_stopped_and_waiting() -> None:
    board = _board(
        squads=[_squad(stopped=True)],
        cards=[_card(MEMBER, shown_in=MEMBER)],
        busy=frozenset({MEMBER}),
    )
    assert status_of(MEMBER, board, "boom")[0] == NEEDS_YOU


async def test_error_beats_working_stopped_and_waiting() -> None:
    board = _board(squads=[_squad(stopped=True)], busy=frozenset({MEMBER}))
    assert status_of(MEMBER, board, "boom") == (ERROR, "boom")


async def test_working_beats_stopped_and_waiting() -> None:
    board = _board(squads=[_squad(stopped=True)], busy=frozenset({MEMBER}))
    assert status_of(MEMBER, board, None) == (WORKING, "")


async def test_a_stopped_member_beats_waiting() -> None:
    board = _board(squads=[_squad(stopped=True)], subagents=frozenset({MEMBER}))
    assert status_of(MEMBER, board, None) == (STOPPED, "")


async def test_a_leader_is_never_stopped_by_its_squad() -> None:
    board = _board(squads=[_squad(stopped=True)])
    assert status_of(LEAD, board, None) == (IDLE, "")


async def test_needs_you_names_what_the_card_wants_to_do() -> None:
    board = _board(cards=[_card(MEMBER, shown_in=LEAD)])
    assert status_of(LEAD, board, None) == (NEEDS_YOU, "wants to use shell")


async def test_a_member_waits_for_an_answer_shown_in_its_leader() -> None:
    board = _board(cards=[_card(MEMBER, shown_in=LEAD)])
    assert status_of(MEMBER, board, None) == (WAITING, "for your answer in lead")


async def test_a_held_card_waits_for_the_leader_to_decide() -> None:
    board = _board(cards=[_card(MEMBER, held=True)])
    assert status_of(MEMBER, board, None) == (WAITING, "its leader decides")


async def test_a_chat_with_subagents_running_waits_for_them() -> None:
    board = _board(subagents=frozenset({LEAD}))
    assert status_of(LEAD, board, None) == (WAITING, "its subagents are running")


async def test_a_leader_with_mail_waiting_from_a_member_at_its_limit_is_waiting() -> (
    None
):
    board = _board(held={LEAD: [MEMBER]})
    assert status_of(LEAD, board, None) == (WAITING, "mail from member is waiting")


async def test_waiting_mail_names_each_member_it_waits_from() -> None:
    board = _board(held={LEAD: ["web:a", MEMBER]})
    assert status_of(LEAD, board, None) == (WAITING, "mail from a, member is waiting")


async def test_waiting_mail_loses_to_needs_you_error_and_working() -> None:
    held = {LEAD: [MEMBER]}
    needs = _board(held=held, cards=[_card(LEAD, shown_in=LEAD)])
    assert status_of(LEAD, needs, None)[0] == NEEDS_YOU
    assert status_of(LEAD, _board(held=held), "boom") == (ERROR, "boom")
    working = _board(held=held, busy=frozenset({LEAD}))
    assert status_of(LEAD, working, None) == (WORKING, "")


def test_cut_line_makes_one_line_and_cuts_to_the_given_limit() -> None:
    assert cut_line("a\n  b") == "a b"
    assert cut_line("x" * (REASON_MAX + 1)) == "x" * (REASON_MAX - 1) + "…"
    assert cut_line("x" * 10, 5) == "xxxx…"


async def test_a_reason_is_one_line_and_cut_to_the_cap() -> None:
    error = "line one\n" + "x" * (REASON_MAX * 2)
    _, reason = status_of("web:a", _board(), error)
    assert "\n" not in reason
    assert len(reason) == REASON_MAX
    assert reason.endswith("…")


class _Recorder:
    """Stands in for the hub: keeps every pushed frame."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    def __call__(self, frame: dict[str, Any]) -> None:
        self.frames.append(frame)


def _statuses(board: Board) -> tuple[SessionStatuses, _Recorder]:
    async def read() -> Board:
        return board

    async def error_of(_thread: str) -> None:
        return None

    recorder = _Recorder()
    return SessionStatuses(read, error_of, _set_error, recorder), recorder


async def test_a_change_is_pushed_once_and_a_repeat_is_not() -> None:
    statuses, recorder = _statuses(_board(busy=frozenset({"web:a"})))
    await statuses.refresh("web:a")
    await statuses.refresh("web:a")
    assert recorder.frames == [
        {"type": "session_status", "thread": "web:a", "status": WORKING, "reason": ""}
    ]


async def test_two_updates_out_of_order_still_end_with_the_newer_status() -> None:
    # The first update reads a busy chat and stalls; the chat goes idle before the
    # second update starts. The second must be sent last, so the page ends idle.
    busy = _board(busy=frozenset({"web:a"}))
    states = [busy, _board()]
    gate = asyncio.Event()

    async def read() -> Board:
        board = states.pop(0)
        await gate.wait()
        return board

    async def error_of(_thread: str) -> None:
        return None

    recorder = _Recorder()
    statuses = SessionStatuses(read, error_of, _set_error, recorder)
    first = asyncio.create_task(statuses.refresh("web:a"))
    second = asyncio.create_task(statuses.refresh("web:a"))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)
    assert [f["status"] for f in recorder.frames] == [WORKING, IDLE]


async def test_a_listing_uses_one_board_and_the_errors_it_is_given() -> None:
    reads: list[int] = []

    async def read() -> Board:
        reads.append(1)
        return _board(busy=frozenset({"web:a"}))

    async def error_of(_thread: str) -> None:
        raise AssertionError("a listing must not read errors one by one")

    statuses = SessionStatuses(read, error_of, _set_error, _Recorder())
    listed = await statuses.listing({"web:a": None, "web:b": "boom"})
    assert listed == {"web:a": (WORKING, ""), "web:b": (ERROR, "boom")}
    assert reads == [1]


async def test_a_listing_pushes_nothing() -> None:
    statuses, recorder = _statuses(_board(busy=frozenset({"web:a"})))
    await statuses.listing({"web:a": None})
    assert recorder.frames == []


async def test_a_forgotten_chat_is_pushed_again_when_it_changes() -> None:
    statuses, recorder = _statuses(_board(busy=frozenset({"web:a"})))
    await statuses.refresh("web:a")
    statuses.forget("web:a")
    await statuses.refresh("web:a")
    assert len(recorder.frames) == 2


async def test_a_squad_change_rechecks_members_and_chats_already_pushed() -> None:
    boards = [_board(squads=[_squad(stopped=True)]), _board()]

    async def read() -> Board:
        return boards[0]

    async def error_of(_thread: str) -> None:
        return None

    recorder = _Recorder()
    statuses = SessionStatuses(read, error_of, _set_error, recorder)
    await statuses.refresh(MEMBER)
    boards.reverse()
    await statuses.refresh_squads()
    assert [(f["thread"], f["status"]) for f in recorder.frames] == [
        (MEMBER, STOPPED),
        (MEMBER, IDLE),
    ]


async def test_a_failed_turn_keeps_its_error_until_the_next_turn_starts() -> None:
    errors: dict[str, str | None] = {}

    async def read() -> Board:
        return _board()

    async def error_of(thread: str) -> str | None:
        return errors.get(thread)

    async def set_error(thread: str, text: str | None) -> None:
        errors[thread] = text

    recorder = _Recorder()
    statuses = SessionStatuses(read, error_of, set_error, recorder)
    await statuses.turn_stopped(MEMBER, "error: boom", True)
    await statuses.turn_started(MEMBER)
    assert [(f["status"], f["reason"]) for f in recorder.frames] == [
        (ERROR, "error: boom"),
        (IDLE, ""),
    ]


async def test_a_card_shown_in_another_chat_pushes_that_chat_as_needs_you() -> None:
    statuses, recorder = _statuses(_board(cards=[_card(MEMBER, shown_in=LEAD)]))
    await statuses.refresh_cards()
    assert (LEAD, NEEDS_YOU) in [(f["thread"], f["status"]) for f in recorder.frames]


async def test_a_card_that_closes_clears_the_chat_it_was_shown_in() -> None:
    boards = [_board(cards=[_card(MEMBER, shown_in=LEAD)])]

    async def read() -> Board:
        return boards[-1]

    async def error_of(_thread: str) -> None:
        return None

    recorder = _Recorder()
    statuses = SessionStatuses(read, error_of, _set_error, recorder)
    await statuses.refresh_cards()
    boards.append(_board())
    await statuses.refresh_cards()
    lead = [f["status"] for f in recorder.frames if f["thread"] == LEAD]
    assert lead == [NEEDS_YOU, IDLE]


async def test_a_status_read_while_its_chat_is_deleted_is_not_pushed() -> None:
    entered, gate = asyncio.Event(), asyncio.Event()

    async def read() -> Board:
        entered.set()
        await gate.wait()
        return _board(busy=frozenset({"web:a"}))

    async def error_of(_thread: str) -> None:
        return None

    recorder = _Recorder()
    statuses = SessionStatuses(read, error_of, _set_error, recorder)
    update = asyncio.create_task(statuses.refresh("web:a"))
    await entered.wait()
    statuses.forget("web:a")
    gate.set()
    await update
    assert recorder.frames == []


async def test_aclose_waits_for_the_updates_already_pending() -> None:
    statuses, recorder = _statuses(_board(busy=frozenset({"web:a"})))
    statuses.changed("web:a")
    await statuses.aclose()
    assert [f["status"] for f in recorder.frames] == [WORKING]


async def test_aclose_refuses_updates_started_after_it() -> None:
    statuses, recorder = _statuses(_board(busy=frozenset({"web:a"})))
    await statuses.aclose()
    statuses.changed("web:a")
    await statuses.aclose()
    assert recorder.frames == []


async def test_a_failed_update_is_logged_and_does_not_stop_the_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def read() -> Board:
        raise RuntimeError("the database is gone")

    async def error_of(_thread: str) -> None:
        return None

    statuses = SessionStatuses(read, error_of, _set_error, _Recorder())
    statuses.changed("web:a")
    await statuses.aclose()
    assert "the database is gone" in caplog.text
