"""A schedule or monitor aimed at another chat, through the real daemon and gate."""

from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.gate_text import ONCE_ONLY_NOTE
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolCall
from chief.squads.service import SquadService
from tests.fakes import text_turn
from tests.peers.test_peers import STRANGER, owner
from tests.squads.test_held_calls import escalate, eventually
from tests.squads.test_lead_daemon import LEADER, squad
from tests.squads.test_squad_cards import cards, results

CREATE = {
    "schedule": {"description": "d", "spec": "@every 3600", "prompt": "p"},
    "monitor": {"description": "d", "pattern": "x"},
}
STORED = {"schedule": "prompt", "monitor": "pattern"}  # what a wake is made of
TIMERS = pytest.mark.parametrize("tool", ["schedule", "monitor"])


async def call(app: App, thread: str, tool: str, **args: Any) -> str:
    """Call a tool as a thread's agent would, through its gate."""
    channel = await app.store.channel(thread)
    assert channel is not None
    session = await app.dispatcher._manager.get_or_create(thread, channel)
    return await session._tools.dispatch(ToolCall("c", tool, args))


async def make(app: App, thread: str, tool: str, words: str) -> None:
    """Make a schedule or monitor for a thread's own chat, holding ``words``."""
    session = await app.dispatcher._manager.get_or_create(thread, "web")
    args = {"action": "create", **CREATE[tool], STORED[tool]: words}
    made = await session._tools.dispatch(ToolCall("c", tool, args))
    assert "created" in made


async def outcome_of(app: App, thread: str) -> str:
    """What the thread is told once its one card closes."""

    async def closed() -> bool:
        return bool(await results(app, thread))

    await eventually(closed)
    return (await results(app, thread))[-1]


async def wakes(app: App, tool: str) -> list[str]:
    """The chat each schedule or monitor wakes."""
    if tool == "schedule":
        return [row.wake_thread for row in await app.cron_service.list_enabled()]
    return [row.wake_thread for row in await app.monitor_service.list_monitors()]


@TIMERS
async def test_neither_auto_mode_nor_a_saved_always_answers_for_the_owner(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    approved = {"gate_approved": ("*", tool)}
    async with squad(tmp_path, sock_path, monkeypatch, [], **approved) as box:
        app = box.app  # auto mode is on, and its judge finds nothing
        await app.store.ensure_session(STRANGER, "imessage")
        SessionFiles().add_rule(LEADER, "allow", tool)
        aimed = {"action": "create", **CREATE[tool], "target_session": STRANGER}
        told = await call(app, LEADER, tool, **aimed)
        assert "waiting for owner approval" in told
        [card] = cards(app)
        assert not card.held and "always" not in card.question.replace(
            ONCE_ONLY_NOTE, ""
        )
        assert await wakes(app, tool) == [] and box.read_by_judge() == []
        box.provider._script.append(text_turn("ok"))
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 1"))

        async def made() -> bool:
            return await wakes(app, tool) == [STRANGER]

        await eventually(made)


@TIMERS
async def test_a_members_leader_is_not_asked_in_the_owners_place(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        squads = app.dispatcher._manager.squads
        assert isinstance(squads, SquadService)
        await squads.set_members_talk("site", False)
        await squads.add("site", STRANGER)
        SessionFiles().set_limits(STRANGER, {"tools": {"set": "full"}})
        aimed = {"action": "create", **CREATE[tool], "target_session": LEADER}
        told = await call(app, STRANGER, tool, **aimed)
        assert "waiting for owner approval" in told
        [card] = cards(app)
        assert not card.held
        assert (await escalate(app, LEADER, id=card.id)).startswith("error: ")
        assert await app.store.unread_threads() == []
        assert await wakes(app, tool) == []


@TIMERS
async def test_moving_a_timer_to_a_chat_with_other_people_waits_for_the_owner(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        await app.store.ensure_session("web:other", "web")
        made = await call(app, LEADER, tool, action="create", **CREATE[tool])
        assert "created" in made
        move = {"action": "retarget", f"{tool}_id": 1}
        between = await call(app, LEADER, tool, **move, target_session="web:other")
        assert "now wakes web:other" in between
        told = await call(app, LEADER, tool, **move, target_session=STRANGER)
        assert "waiting for owner approval" in told
        assert await wakes(app, tool) == ["web:other"]
        assert not cards(app)[-1].held


@TIMERS
@pytest.mark.parametrize("change", [None, "words", "chat"])
async def test_a_move_shows_the_owner_the_stored_words_and_holds_only_for_them(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    change: str | None,
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        await app.store.ensure_session("web:other", "web")
        await make(app, "web:other", tool, "WORDS-SHOWN")
        row = {f"{tool}_id": 1}
        aimed = {"action": "retarget", **row, "target_session": STRANGER}
        told = await call(app, LEADER, tool, **aimed)
        [card] = cards(app)
        assert "WORDS-SHOWN" in card.question and "web:other" in card.question
        assert "WORDS-SHOWN" not in told  # the owner's to read, not the caller's
        if change == "words":  # a deleted row's id is given out again
            await call(app, "web:other", tool, action="delete", **row)
            await make(app, "web:other", tool, "WORDS-SWAPPED")
        elif change == "chat":
            await call(app, LEADER, tool, action="retarget", **row)
        box.provider._script.append(text_turn("ok"))
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 1"))
        outcome = await outcome_of(app, LEADER)
        assert "WORDS" not in outcome
        if change is None:
            assert await wakes(app, tool) == [STRANGER]
        else:
            assert "changed since the owner was asked" in outcome
            left = {"words": "web:other", "chat": LEADER}[change]
            assert await wakes(app, tool) == [left]


async def test_a_chat_cannot_pass_the_owner_words_of_its_own_as_the_stored_ones(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        await make(app, LEADER, "schedule", "WORDS-REAL")
        forged = {"stored": {"prompt": "WORDS-FORGED"}, "target_session": STRANGER}
        await call(app, LEADER, "schedule", action="retarget", schedule_id=1, **forged)
        [card] = cards(app)
        assert "WORDS-REAL" in card.question and "WORDS-FORGED" not in card.question
        made = {"action": "create", **CREATE["schedule"], "stored": {"prompt": "x"}}
        assert "error" in await call(app, LEADER, "schedule", **made)
