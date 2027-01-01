"""A schedule or monitor aimed at another chat, through the real daemon and gate."""

from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.gate_text import ONCE_ONLY_NOTE
from chief.persistence.models import ScheduleRow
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


async def store_row(app: App, tool: str, thread: str, channel: str, words: str) -> None:
    """Store a schedule or monitor that wakes ``thread``, holding ``words``."""
    await app.store.ensure_session(thread, channel)
    wake: dict[str, Any] = {
        "description": "d",
        "wake_channel": channel,
        "wake_thread": thread,
    }
    if tool == "schedule":
        await app.cron_service.create(**wake, spec="@every 3600", prompt=words)
    else:
        predicate = {"kind": "code", "pattern": words}
        await app.monitor_service.create(
            **wake, watch_channel="web", predicate=predicate
        )


async def reword(
    app: App, tool: str, words: str, remake: Callable[[], Awaitable[None]]
) -> None:
    """Change what row 1 does, after a card showed what it did."""
    if tool == "monitor":  # a deleted monitor's id is given out again
        assert await app.monitor_service.delete(1)
        await remake()
        return
    async with app.cron_service._factory() as db:  # a schedule's id never is
        row = await db.get(ScheduleRow, 1)
        assert row is not None
        row.prompt = words
        await db.commit()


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
async def test_a_move_shows_the_owner_the_stored_words_and_asks_again_if_changed(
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
        if change == "words":
            swapped = "WORDS-SWAPPED"
            await reword(
                app, tool, swapped, partial(make, app, "web:other", tool, swapped)
            )
        elif change == "chat":
            await call(app, LEADER, tool, action="retarget", **row)
        box.provider._script.append(text_turn("ok"))
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 1"))
        outcome = await outcome_of(app, LEADER)
        assert "WORDS" not in outcome
        if change is None:
            assert await wakes(app, tool) == [STRANGER]
        else:
            assert outcome.startswith("scope changed #1")
            left = {"words": "web:other", "chat": LEADER}[change]
            assert await wakes(app, tool) == [left]
            [again] = cards(app)
            now = {"words": "WORDS-SWAPPED", "chat": LEADER}[change]
            assert again.id == 2 and now in again.question


@TIMERS
@pytest.mark.parametrize("asks", ["config", "chat"])
async def test_a_tool_that_always_asks_still_shows_what_a_moved_row_holds(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    asks: str,
) -> None:
    always = {"gate_always_ask": (tool,)} if asks == "config" else {}
    async with squad(tmp_path, sock_path, monkeypatch, [], **always) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        if asks == "chat":
            SessionFiles().add_rule(LEADER, "ask", tool)
        await store_row(app, tool, "web:other", "web", "WORDS-SHOWN")
        aimed = {"action": "retarget", f"{tool}_id": 1, "target_session": STRANGER}
        assert "waiting for owner" in await call(app, LEADER, tool, **aimed)
        [card] = cards(app)
        assert "WORDS-SHOWN" in card.question


@TIMERS
@pytest.mark.parametrize("asks", ["config", "chat"])
async def test_an_approved_move_asks_again_once_the_row_ties_in_other_people(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    asks: str,
) -> None:
    always = {"gate_always_ask": (tool,)} if asks == "config" else {}
    async with squad(tmp_path, sock_path, monkeypatch, [], **always) as box:
        app = box.app
        await app.store.ensure_session(STRANGER, "imessage")
        if asks == "chat":
            SessionFiles().add_rule(LEADER, "ask", tool)
        aimed = {"action": "retarget", f"{tool}_id": 1}  # no row has that id yet
        assert "waiting for owner" in await call(app, LEADER, tool, **aimed)
        await store_row(app, tool, STRANGER, "imessage", "WORDS-NEW")
        box.provider._script.append(text_turn("ok"))
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 1"))
        assert (await outcome_of(app, LEADER)).startswith("scope changed #1")
        assert await wakes(app, tool) == [STRANGER]
        [again] = cards(app)
        assert "WORDS-NEW" in again.question


@TIMERS
@pytest.mark.parametrize(
    "extra", [{"stored": {"prompt": "a guess"}}, {"prompt": "words"}, {"fresh": False}]
)
async def test_a_move_that_carries_anything_else_is_refused(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    extra: dict[str, object],
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session("web:third", "web")
        await store_row(app, tool, "web:other", "web", "WORDS-REAL")
        aimed = {"action": "retarget", f"{tool}_id": 1, "target_session": "web:third"}
        refused = await call(app, LEADER, tool, **aimed, **extra)
        assert refused.startswith("error: ") and next(iter(extra)) in refused
        assert cards(app) == [] and await wakes(app, tool) == ["web:other"]
        # What a model leaves empty is not shown as anything.
        moved = await call(app, LEADER, tool, **aimed, description=None)
        assert "now wakes web:third" in moved


@TIMERS
@pytest.mark.parametrize("action", ["create", "list", "delete"])
async def test_no_call_of_a_chats_own_names_stored_words(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    action: str,
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        args = {"action": action, **CREATE[tool], "stored": None}
        refused = await call(box.app, LEADER, tool, **args)
        assert refused.startswith("error: ") and "stored" in refused
        assert await wakes(box.app, tool) == []


@pytest.mark.parametrize("tool", ["session", "squad"])
@pytest.mark.parametrize("name", ["schedules", "shown"])
async def test_a_delete_takes_no_shown_schedules_from_the_model(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    name: str,
) -> None:
    always = {"gate_always_ask": (tool,)}
    async with squad(tmp_path, sock_path, monkeypatch, [], **always) as box:
        await box.app.store.ensure_session("web:third", "web")
        args = {"action": "delete", "thread_key": "web:third", name: ["made up"]}
        refused = await call(box.app, LEADER, tool, **args)
        assert refused == f"error: {tool} takes no argument `{name}`"
        assert cards(box.app) == []
        assert await box.app.store.channel("web:third") == "web"


@TIMERS
@pytest.mark.parametrize("asks", ["config", "chat"])
async def test_a_move_between_owner_chats_that_is_carded_shows_what_the_row_holds(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    asks: str,
) -> None:
    always = {"gate_always_ask": (tool,)} if asks == "config" else {}
    async with squad(tmp_path, sock_path, monkeypatch, [], **always) as box:
        app = box.app
        await app.store.ensure_session("web:third", "web")
        if asks == "chat":
            SessionFiles().add_rule(LEADER, "ask", tool)
        await store_row(app, tool, "web:other", "web", "WORDS-SHOWN")
        aimed = {"action": "retarget", f"{tool}_id": 1, "target_session": "web:third"}
        told = await call(app, LEADER, tool, **aimed)
        assert "waiting for owner" in told and "WORDS" not in told
        [card] = cards(app)
        assert "WORDS-SHOWN" in card.question
        swapped = "WORDS-SWAPPED"
        again_made = partial(store_row, app, tool, "web:other", "web", swapped)
        await reword(app, tool, swapped, again_made)
        box.provider._script += [text_turn("ok"), text_turn("ok")]
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 1"))
        assert (await outcome_of(app, LEADER)).startswith("scope changed #1")
        assert await wakes(app, tool) == ["web:other"]
        [again] = cards(app)
        assert "WORDS-SWAPPED" in again.question
        assert app.dispatcher.resolve_approval(owner("web", LEADER, "yes 2"))

        async def moved() -> bool:
            return await wakes(app, tool) == ["web:third"]

        await eventually(moved)


@TIMERS
async def test_a_move_between_owner_chats_raises_no_card_of_its_own(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        app = box.app
        await app.store.ensure_session("web:third", "web")
        await store_row(app, tool, "web:other", "web", "WORDS")
        aimed = {"action": "retarget", f"{tool}_id": 1, "target_session": "web:third"}
        assert "now wakes web:third" in await call(app, LEADER, tool, **aimed)
        assert cards(app) == []
