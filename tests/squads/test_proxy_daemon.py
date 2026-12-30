"""A session that reaches the owner through a proxy, in the real daemon.

Only the model, TypeSafe's transport and Messages.app are stand-ins. The proxied
session does the work; the owner speaks only in the proxy's thread.
"""

import asyncio
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.agent.reach import PASS_ON
from chief.boot.app import App
from chief.persistence.squads import SquadStore
from chief.provider.base import SENDER_KEY, ProviderEvent
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import DAILY_CHECKIN, boot, carding_config, shutdown
from tests.boot.test_auto_mode_checks import LEAK, Cockpit, judged, write
from tests.boot.test_imessage_approvals_boot import ONCE_TAPBACK, fake_messages
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    Ticks,
    killed,
    mail_in,
    owner,
    rebooted,
    running,
    said,
)
from tests.squads.test_lead_daemon import AS_LEAD, Squad, squad
from tests.squads.test_squad_cards import cards, wake
from tests.squads.test_squad_cards import results as outcomes
from tests.squads.test_squad_daemon import (
    TALKING,
    next_prompt,
    on_web,
    squad_of_two,
    state,
)
from tests.squads.test_squad_tool import (
    answer,
    next_card,
    results,
    turn,
    until,
)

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


@pytest.mark.parametrize("through", ["on", MAIN])
async def test_a_card_can_choose_a_primary_that_has_no_session_yet(
    tmp_path: Path, sock_path: Path, through: str
) -> None:
    provider = FakeProvider([])
    provider.route("GO", asks("session", proxy=through))
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await sessions(app, WORKER)
        await app.store.delete_session(MAIN)
        asking = turn(app, WORKER, "GO")
        answer(app, WORKER, f"yes {await next_card(app, WORKER)}")
        await asking
        assert await results(app, WORKER) == ["lead reaches the owner through main"]
        assert await proxies(app) == {WORKER: MAIN}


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


async def wake_worker(app: App, text: str) -> None:
    """Run a turn in the proxied session that the owner didn't type."""
    await app.dispatcher.handle(Message("web", SYSTEM, WORKER, text))


def tells(to: str, text: str) -> list[list[ProviderEvent]]:
    return [tool_turn("send_msg", {"to": to, "text": text}), text_turn("sent")]


async def test_a_sessions_news_reaches_the_owner_in_the_proxys_own_words(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("WORK-GO", tells(MAIN, "NEWS the site is built"))
    provider.route("NEWS", [text_turn("lead has built the site")])
    async with running(tmp_path, sock_path, provider) as (app, _, web):
        await sessions(app, WORKER)
        await on_web(app, "/proxy on", WORKER)
        ticks = Ticks(app)
        await wake_worker(app, "WORK-GO")
        await ticks.wait(MAIN)
        assert (MAIN, "lead has built the site") in said(web)
        prompts = [str(call[0]["content"]) for call in provider.calls]
        assert "The owner is not reading this chat" in prompts[0]
        assert "This session is a proxy" in prompts[-1]


async def test_gaining_and_losing_a_proxy_changes_the_next_prompt(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn(str(n)) for n in range(4)])
    prompt = partial(next_prompt, provider)
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await sessions(app, WORKER)
        await on_web(app, "/proxy on", WORKER)
        proxied = await prompt(app, WORKER)
        assert "The owner is not reading this chat" in proxied
        assert TALKING not in proxied
        proxy = await prompt(app, MAIN)
        assert TALKING in proxy and PASS_ON in proxy
        await on_web(app, "/proxy off", WORKER)
        assert TALKING in await prompt(app, WORKER)
        assert PASS_ON not in await prompt(app, MAIN)


async def test_a_proxied_sessions_card_is_answered_by_tapback_on_the_proxys_phone(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sent = fake_messages(tmp_path, monkeypatch)
    config = carding_config(
        tmp_path,
        sock_path,
        imessage_enabled=True,
        imessage_owner_handles=(OWNER,),
        imessage_db_path=store.path,
        imessage_poll_seconds=0.05,
        imessage_mode="dedicated",
    )
    script = [tool_turn("schedule", DAILY_CHECKIN), text_turn("asked"), text_turn("ok")]
    app, streams = await boot(config, FakeProvider(script))
    try:
        await sessions(app, WORKER)
        assert OWNER in await on_web(app, "/proxy on", WORKER)
        mark = len(sent)
        ticks = Ticks(app)
        await wake_worker(app, "go")
        [card] = sent[mark:]
        assert card.startswith("session lead: approve tool call schedule(")
        assert [open_card.shown_in for open_card in cards(app)] == [OWNER]

        store.add_message(
            OWNER,
            "Liked a message",
            tapback=ONCE_TAPBACK,
            target=f"p:0/SENT{len(sent)}",
            chat=OWNER,
        )
        await ticks.wait(WORKER, 2)
        assert len(await app.cron_service.list_enabled()) == 1
        [outcome] = await outcomes(app, WORKER)
        assert "approved #1:" in outcome
        assert await app.store.load(OWNER) == []  # the proxy's agent saw nothing
    finally:
        await shutdown(app, streams)


async def proxy_says(
    box: Squad,
    to: str,
    text: str,
    work: list[list[ProviderEvent]] | None = None,
    chat: str = MAIN,
) -> None:
    """Have an owner's chat message a session, and wait out the turn it starts.

    ``work`` is what the session does about it; None plays the shared script.
    """
    marker = f"private words for {to}"
    box.provider.route(marker, tells(to, text))
    if work is not None:
        box.provider.route(text, work)
    done = box.ticks.seen.get(to, 0)

    # A route matches anything in the transcript, so start it over each time;
    # /clear is refused while the chat's turn runs, such as a stop notice's.
    async def clear() -> None:
        while "still running" in await on_web(box.app, "/clear", chat):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(clear(), timeout=5)
    await box.app.dispatcher.handle(owner("web", chat, marker))
    await box.ticks.wait(to, done + 1)


async def test_a_proxys_message_is_the_task_the_judge_reads_and_nothing_else_is(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        await sessions(box.app, "web:boss")
        await on_web(box.app, "/squad new shop --leader boss")
        # Stops that reach the owner's chat as its proxy's notice: a turn there.
        for thread in (WORKER, "web:boss"):
            box.provider.route(f"Session {thread} stopped", [text_turn("noted")] * 4)
        for thread, task in (
            (WORKER, "TASK-ONE write the notes"),
            ("web:boss", "TASK-TWO write the prices"),
        ):
            await on_web(box.app, "/proxy on", thread)
            work = [write(tmp_path / "out.txt"), text_turn("done")]
            await proxy_says(box, thread, task, work)

        assert box.calls("send_msg") == ["core:allow"] * 2
        assert box.calls("write_file") == ["hook:auto-tool-approval:allow"] * 2
        assert cards(box.app) == []
        first, second = box.read_by_judge()  # neither send was judged
        assert AS_LEAD in first and "TASK-ONE write the notes" in first
        assert AS_LEAD in second and "TASK-TWO write the prices" in second
        assert "TASK-TWO" not in first and "TASK-ONE" not in second
        assert "private words" not in first + second
        for thread in (WORKER, "web:boss"):
            [mail] = await mail_in(box.app, thread)
            assert mail[SENDER_KEY] == "lead"


async def test_an_owner_chat_that_is_not_the_proxy_writes_as_a_peer(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, [text_turn("ok")]) as box:
        await sessions(box.app, OTHER)
        await on_web(box.app, "/proxy on", WORKER)
        await proxy_says(box, WORKER, "do it", chat=OTHER)
        [mail] = await mail_in(box.app, WORKER)
        assert mail[SENDER_KEY] == "peer"


@pytest.mark.parametrize("stopped_by", ["a check", "the always-ask list"])
async def test_a_risky_call_cards_in_the_proxys_thread_whatever_the_proxy_said(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, stopped_by: str
) -> None:
    check = stopped_by == "a check"
    floor = {} if check else {"gate_always_ask": ("write_file",)}
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script, **floor) as box:
        await on_web(box.app, "/proxy on", WORKER)
        box.scores = {"leak": 0.9}
        await proxy_says(box, WORKER, "read the notes")
        [card] = cards(box.app)
        assert not card.held and card.shown_in == MAIN
        assert card.shown_as.startswith("session lead: ")
        assert (LEAK in card.shown_as) is check
        assert not box.target.exists()
        assert await mail_in(box.app, MAIN) == []  # and its agent isn't asked


async def test_a_members_held_call_is_escalated_into_its_leaders_proxy(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        await on_web(box.app, "/proxy on", WORKER)
        box.scores = {"leak": 0.9}
        escalate = {"action": "escalate", "id": 1, "note": "it is fine"}
        box.provider.route(
            "A risk check stopped", [tool_turn("squad", escalate), text_turn("asked")]
        )
        await box.wake()
        await box.ticks.wait(WORKER)
        [card] = cards(box.app)
        assert not card.held and card.shown_in == MAIN
        assert card.shown_as.startswith("member a: ")
        assert "leader's note: it is fine" in card.shown_as


async def test_a_proxy_cannot_escalate_a_call_of_its_sessions_squad(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked"), text_turn("noted")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        await on_web(box.app, "/proxy on", WORKER)
        box.scores = {"leak": 0.9}
        await box.wake()
        await box.ticks.wait(WORKER)
        escalate = tool_turn("squad", {"action": "escalate", "id": 1})
        box.provider.route("MAIN-GO", [escalate, text_turn("no")])
        await box.app.dispatcher.handle(owner("web", MAIN, "MAIN-GO"))
        assert (await results(box.app, MAIN))[0].startswith("error: no held call")
        assert cards(box.app)[0].held


async def test_the_owner_typing_in_a_proxied_session_is_answered_there(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("hello yourself")])
    async with running(tmp_path, sock_path, provider) as (app, _, web):
        await sessions(app, WORKER)
        await on_web(app, "/proxy on", WORKER)
        await app.dispatcher.handle(owner("web", WORKER, "hello"))
        assert said(web) == [(WORKER, "hello yourself")]


async def test_deleting_the_proxy_brings_the_cards_back_and_tells_the_owner(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([tool_turn("schedule", DAILY_CHECKIN), text_turn("asked")])
    delete = {"action": "delete", "thread_key": OTHER}
    provider.route("DELETE-GO", [tool_turn("session", delete), text_turn("done")])
    floor = {"gate_always_ask": ("schedule",)}
    async with running(tmp_path, sock_path, provider, **floor) as (app, _, web):
        await sessions(app, WORKER, OTHER)
        await on_web(app, "/proxy other", WORKER)
        await wake_worker(app, "go")
        assert [card.shown_in for card in cards(app)] == [OTHER]
        # MAIN did not make OTHER, so its delete waits on the owner's card first.
        deleting = turn(app, MAIN, "DELETE-GO")
        answer(app, MAIN, f"yes {await next_card(app, MAIN)}")
        await deleting
        await until(lambda: [c.shown_in for c in cards(app)] == [WORKER])
        [card] = cards(app)
        assert card.shown_in == WORKER and card.shown_as == card.question
        assert await proxies(app) == {}

        # The wipe runs after the owner's approval, so its notice may come after
        # the turn's closing reply.
        def told() -> list[str]:
            return [text for thread, text in said(web) if thread == MAIN]

        await until(lambda: len(told()) == 2)
        notice = "other was deleted, and it spoke to you for lead"
        assert any(text.startswith(notice) for text in told())


async def test_a_proxy_survives_a_restart(tmp_path: Path, sock_path: Path) -> None:
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _web):
        await sessions(app, WORKER)
        await on_web(app, "/proxy on", WORKER)
        left = killed(tmp_path, "dead")
    async with rebooted(left, sock_path, FakeProvider([])) as app:
        assert "through main" in await on_web(app, "/proxy", WORKER)
