"""An agent adding a chat the owner took out of auto mode asks the owner first.

Through the real daemon, tool, package hook and cards; only the model is faked.
"""

import asyncio
from pathlib import Path

import pytest

from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner
from tests.squads.test_lead_daemon import LEADER, Squad, squad
from tests.squads.test_squad_daemon import on_web, squad_of_two, state
from tests.squads.test_squad_tool import (
    answer,
    next_card,
    open_card,
    open_cards,
    results,
    turn,
)

OFF = "/auto-mode-this-session off"
ALONE = {"site": (LEADER, ["web:a"])}
JOINED = {"site": (LEADER, ["web:a", "web:b"])}


def adding(provider: FakeProvider, session: str = "b") -> None:
    """Have the leader add ``session`` when told LEAD-GO."""
    add = tool_turn("squad", {"action": "add", "session": session})
    provider.route("LEAD-GO", [add, text_turn("done")])


async def pinned_off(box: Squad) -> None:
    await box.app.store.ensure_session("web:b", "web")
    await on_web(box.app, OFF, "web:b")


@pytest.mark.parametrize(("verdict", "after"), [("yes", JOINED), ("no", ALONE)])
async def test_adding_a_chat_pinned_off_asks_first(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    after: dict[str, tuple[str, list[str]]],
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        await pinned_off(box)
        adding(box.provider)
        pending = turn(box.app, LEADER, "LEAD-GO")
        card = await next_card(box.app, LEADER)
        question = open_card(box.app, LEADER, card).question
        assert '"b"' in question and "auto mode" in question
        assert await state(box.app) == ALONE
        answer(box.app, LEADER, f"{verdict} {card}")
        await asyncio.wait_for(pending, 5)
        assert open_cards(box.app, LEADER) == []
        assert await state(box.app) == after
        [reply] = await results(box.app, LEADER)
        assert reply.startswith("added b" if verdict == "yes" else "not added")


@pytest.mark.parametrize(
    ("session", "word"), [("b", "clear"), ("b", "on"), ("new", "off")]
)
async def test_any_other_add_has_no_card(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    word: str,
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        await pinned_off(box)
        await on_web(box.app, f"/auto-mode-this-session {word}", "web:b")
        adding(box.provider, session)
        await asyncio.wait_for(
            box.app.dispatcher.handle(owner("web", LEADER, "LEAD-GO")), 5
        )
        assert await state(box.app) == {"site": (LEADER, ["web:a", f"web:{session}"])}


async def test_the_owners_own_add_of_a_chat_pinned_off_has_no_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        await pinned_off(box)
        await asyncio.wait_for(on_web(box.app, "/squad add site b"), 5)
        assert await state(box.app) == JOINED


@pytest.mark.parametrize(("second", "after"), [("yes", JOINED), ("no", ALONE)])
async def test_a_full_squad_asks_about_the_chat_and_then_the_limit(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    second: str,
    after: dict[str, tuple[str, list[str]]],
) -> None:
    full = {"squads_max_members": 1}
    async with squad(tmp_path, sock_path, monkeypatch, [], **full) as box:
        await pinned_off(box)
        adding(box.provider)
        pending = turn(box.app, LEADER, "LEAD-GO")
        first = await next_card(box.app, LEADER)
        assert "auto mode" in open_card(box.app, LEADER, first).question
        answer(box.app, LEADER, f"yes {first}")
        card = await next_card(box.app, LEADER, after=first)
        assert "at its limit" in open_card(box.app, LEADER, card).question
        assert await state(box.app) == ALONE
        answer(box.app, LEADER, f"{second} {card}")
        await asyncio.wait_for(pending, 5)
        assert await state(box.app) == after


async def test_a_squad_that_changed_while_the_owner_decided_is_left_alone(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        await pinned_off(box)
        adding(box.provider)
        pending = turn(box.app, LEADER, "LEAD-GO")
        card = await next_card(box.app, LEADER)
        await on_web(box.app, "/squad rename site shop", "web:other")
        answer(box.app, LEADER, f"yes {card}")
        await asyncio.wait_for(pending, 5)
        assert await state(box.app) == {"shop": (LEADER, ["web:a"])}
        [reply] = await results(box.app, LEADER)
        assert "changed while the owner decided" in reply


async def test_without_the_package_an_add_has_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    adding(provider)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:b", "web")
        await asyncio.wait_for(
            app.dispatcher.handle(owner("web", LEADER, "LEAD-GO")), 5
        )
        assert await state(app) == JOINED
