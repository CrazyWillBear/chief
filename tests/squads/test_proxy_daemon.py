"""A session that reaches the owner through a proxy, in the real daemon.

Only the model, TypeSafe's transport and Messages.app are stand-ins. The proxied
session does the work; the owner speaks only in the proxy's thread.
"""

from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.persistence.squads import SquadStore
from chief.provider.base import SENDER_KEY, ProviderEvent
from tests.boot.test_auto_mode_checks import Cockpit, judged
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, mail_in, owner, running
from tests.squads.test_squad_cards import cards, wake
from tests.squads.test_squad_daemon import on_web, squad_of_two, state
from tests.squads.test_squad_tool import answer, next_card, results, turn

WORKER, MAIN, OTHER = "web:lead", "web:main", "web:other"


async def proxies(app: App) -> dict[str, str]:
    """The stored proxies, read past the service."""
    return await SquadStore(app.store._factory).proxies()


async def sessions(app: App, *names: str) -> None:
    for name in names:
        await app.store.ensure_session(name, "web")


def asks(tool: str, **args: Any) -> list[list[ProviderEvent]]:
    return [tool_turn(tool, {"action": "proxy", **args}), text_turn("done")]


@pytest.mark.parametrize("bypass", ["auto-mode", "everything approved"])
@pytest.mark.parametrize("tool", ["session", "squad"])
async def test_a_session_changing_its_own_proxy_always_asks_the_owner(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bypass: str,
    tool: str,
) -> None:
    box = Cockpit(tmp_path, FakeProvider([]))
    settings: dict[str, Any] = {"gate_approved": ("*",)}
    if bypass == "auto-mode":
        settings = {**judged(tmp_path, monkeypatch, box), "gate_approved": ()}
    box.provider.route("GO", asks(tool, proxy="on"))
    async with squad_of_two(tmp_path, sock_path, box.provider, **settings) as app:
        asking = turn(app, WORKER, "GO")
        card = await next_card(app, WORKER)
        assert await proxies(app) == {}
        answer(app, WORKER, f"yes {card}")
        await asking
        assert await proxies(app) == {WORKER: MAIN}
        assert await results(app, WORKER) == ["lead reaches the owner through main"]


async def test_a_denied_proxy_changes_nothing_and_the_same_one_asks_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    again = asks("session", proxy="on")
    provider.route("GO", [*asks("session", proxy="off"), *again])
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await sessions(app, WORKER, MAIN)
        await on_web(app, "/proxy on", WORKER)
        assert cards(app) == []  # the owner's own command needs no card
        # Its cards show in the proxy's thread, this one as well.
        asking = turn(app, WORKER, "GO")
        answer(app, MAIN, f"no {await next_card(app, MAIN)}")
        await asking
        await app.dispatcher.handle(owner("web", WORKER, "GO on"))
        denied, same = await results(app, WORKER)
        assert "did not approve" in denied
        assert "already" in same
        assert await proxies(app) == {WORKER: MAIN}


@pytest.mark.parametrize(
    ("tool", "args"),
    [("session", {"thread_key": WORKER}), ("squad", {"name": "site"})],
)
async def test_asked_in_chat_an_agent_sets_another_sessions_or_a_squads_proxy(
    tmp_path: Path, sock_path: Path, tool: str, args: dict[str, str]
) -> None:
    provider = FakeProvider([])
    provider.route("GO", asks(tool, proxy=OTHER, **args))
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await sessions(app, OTHER)
        asking = turn(app, MAIN, "GO")
        card = await next_card(app, MAIN)
        [shown] = cards(app)
        assert '"lead"' in shown.question and '"other"' in shown.question
        answer(app, MAIN, f"yes {card}")
        await asking
        assert await proxies(app) == {WORKER: OTHER}


async def test_a_refused_proxy_raises_no_card(tmp_path: Path, sock_path: Path) -> None:
    provider = FakeProvider([])
    provider.route("GO", asks("session", proxy="on", thread_key="web:a"))
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(owner("web", MAIN, "GO"))
        [refused] = await results(app, MAIN)
        assert refused.startswith("error: a can't have a proxy")
        assert cards(app) == []


async def test_a_member_cannot_ask_for_a_session_outside_its_squad(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("MEMBER-GO", asks("session", proxy="on", thread_key=OTHER))
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await sessions(app, OTHER)
        await wake(app)
        [refused] = await results(app, "web:a")
        assert refused.startswith("error: a member of squad site can reach only")
        assert cards(app) == []


async def test_a_squad_an_agent_creates_from_a_chat_reaches_the_owner_through_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    create = {"action": "create", "name": "site", "message": "LEAD-GO build it"}
    provider.route("MAIN-GO", [tool_turn("squad", create), text_turn("created")])
    provider.route("LEAD-GO", [text_turn("on it")])
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("web", OTHER, "MAIN-GO"))
        await ticks.wait("web:site-lead")
        assert await proxies(app) == {"web:site-lead": OTHER}
        [brief] = await mail_in(app, "web:site-lead")
        assert brief[SENDER_KEY] == "lead"
        [made] = await results(app, OTHER)
        assert "reaches the owner through other" in made
        assert cards(app) == []

        await on_web(app, "/squad new shop --leader boss", MAIN)
        assert set(await state(app)) == {"site", "shop"}
        assert await proxies(app) == {"web:site-lead": OTHER}


async def test_an_agents_add_says_that_the_new_member_lost_its_proxy(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    add = {"action": "add", "session": "b"}
    provider.route("GO", [tool_turn("squad", add), text_turn("added")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await sessions(app, "web:b", MAIN)
        await on_web(app, "/proxy on", "web:b")
        await app.dispatcher.handle(owner("web", WORKER, "GO"))
        assert "b no longer has a proxy" in (await results(app, WORKER))[0]
