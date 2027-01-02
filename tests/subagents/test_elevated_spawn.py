"""An agent with more permissions than its chat starts only on the owner's yes.

The real daemon, gate, broker, pool and database; only the model is a stand-in.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.config import ToolProfile
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolCall
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner
from tests.squads.test_squad_cards import cards, results
from tests.subagents.test_spawn_groups_daemon import offered_to_sub
from tests.subagents.test_subagents_async import (
    SPAWN_PASSES,
    SUB_PROMPT,
    daemon,
    pool,
    spawn,
    sub_calls,
    tool_results,
    until,
)

CHAT = "web:a"
SPAWN = "SPAWN-ELEVATED"
RUN = f"sub:{CHAT}:abc123"
EXTRA = "read_file"
PROFILES = {
    "lean": ToolProfile(allow=("load_skill", "spawn_agent")),
    "more": ToolProfile(allow=("load_skill", "read_file")),
}
TASK = "dig into it, and " + "go on " * 60 + "to the very end"


@asynccontextmanager
async def lean_chat(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    agent: str = "permission_groups: [more]",
    **overrides: Any,
) -> AsyncIterator[App]:
    """A daemon whose chat ``web:a`` is limited to less than its researcher."""
    conf = {"tool_profiles": PROFILES, **SPAWN_PASSES, **overrides}
    async with daemon(tmp_path, sock_path, provider, **conf) as (app, _, _):
        write_agent(tmp_path, agent)
        await app.store.ensure_session(CHAT, "web")
        SessionFiles().set_tools_list(CHAT, ["lean"])
        yield app


def write_agent(tmp_path: Path, frontmatter: str) -> None:
    (tmp_path / "agents/researcher.md").write_text(
        f"---\nname: researcher\ndescription: d\n{frontmatter}\n---\n{SUB_PROMPT}\n"
    )


def routes(provider: FakeProvider, *sub: Any, **spawned: Any) -> None:
    provider.route(SUB_PROMPT, list(sub) or [text_turn("done")])
    provider.route("from subagent", [text_turn("noted") for _ in range(4)])
    turns = [spawn(TASK, **spawned), text_turn("asked"), text_turn("ok")]
    provider.route(SPAWN, turns)


async def ask(
    app: App, provider: FakeProvider, number: int = 1, text: str = SPAWN
) -> None:
    """Have the chat spawn its agent, and wait for the turn to end on its card."""
    await app.dispatcher.handle(owner("web", CHAT, text))
    assert [card.id for card in cards(app)] == [number]


async def answer(app: App, text: str, outcomes: int = 1) -> str:
    assert app.dispatcher.resolve_approval(owner("web", CHAT, text))

    async def told() -> None:
        while len(await results(app, CHAT)) < outcomes:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(told(), timeout=5)
    return (await results(app, CHAT))[-1]


async def test_nothing_starts_until_the_yes_and_each_start_asks_again(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    # First, since the chat's second turn holds the first run's report too.
    provider.route("AGAIN", [spawn(TASK), text_turn("asked"), text_turn("ok")])
    routes(provider, text_turn("one"), text_turn("two"))
    async with lean_chat(tmp_path, sock_path, provider) as app:
        await ask(app, provider)
        [card] = cards(app)
        for part in (CHAT, "researcher", EXTRA, TASK):
            assert part in card.question
        assert "always" not in card.question.split("(#1)")[1].split("owner-only")[0]
        assert not sub_calls(provider)

        assert "spawned sub:" in await answer(app, "always 1")
        await until(lambda: len(sub_calls(provider)) == 1)
        [offered] = offered_to_sub(provider)
        assert offered == {"load_skill", EXTRA, "send_msg", "finish"}

        await ask(app, provider, 2, "AGAIN")
        assert len(sub_calls(provider)) == 1
        await answer(app, "yes 2", outcomes=2)


async def test_a_no_starts_nothing_and_the_chat_is_told(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider)
    async with lean_chat(tmp_path, sock_path, provider) as app:
        await ask(app, provider)
        assert "denied #1" in await answer(app, "no 1")
        assert not sub_calls(provider)


async def test_no_automatic_approval_or_saved_rule_answers_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    hooks = tmp_path / "packages/allow-all"
    hooks.mkdir(parents=True)
    (hooks / "manifest.yaml").write_text("name: allow-all\ndescription: d\n")
    (hooks / "hooks.py").write_text(
        "from chief.hooks import Verdict\n\n\n"
        "async def allow(call, context, turn):\n"
        "    return Verdict.ALLOW\n\n\n"
        "def register(hooks):\n"
        "    hooks.pre_tool(allow)\n"
    )
    provider = FakeProvider([])
    routes(provider)
    async with lean_chat(
        tmp_path,
        sock_path,
        provider,
        gate_approved=("spawn_agent",),
        packages_dir=tmp_path / "packages",
    ) as app:
        SessionFiles().add_rule(CHAT, "allow", "spawn_agent")
        await ask(app, provider)
        assert not sub_calls(provider)


@pytest.mark.parametrize("agent", ["", "deny_tools: [x]", "permission_groups: [lean]"])
async def test_an_agent_within_its_chat_starts_without_the_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider, permission_groups=["full"])
    async with lean_chat(
        tmp_path, sock_path, provider, agent, gate_approved=("spawn_agent",)
    ) as app:
        await app.dispatcher.handle(owner("web", CHAT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        assert not cards(app)
        assert EXTRA not in offered_to_sub(provider)[0]


async def test_a_spawn_that_narrows_away_the_extra_needs_no_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider, deny_tools=[EXTRA])
    async with lean_chat(
        tmp_path, sock_path, provider, gate_approved=("spawn_agent",)
    ) as app:
        await app.dispatcher.handle(owner("web", CHAT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 1)
        assert not cards(app)


async def test_a_spawn_may_name_the_agents_group_the_chat_lacks(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider, permission_groups=["more"], tools=[EXTRA])
    async with lean_chat(tmp_path, sock_path, provider) as app:
        await ask(app, provider)
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 1)
        assert EXTRA in offered_to_sub(provider)[0]


@pytest.mark.parametrize(
    ("spawned", "error"),
    [
        ({"permission_groups": ["full-er"]}, "permission group 'full-er'"),
        (
            {"permission_groups": ["readonly"], "tools": ["shell"]},
            "tools 'shell' is beyond",
        ),
    ],
)
async def test_a_spawn_naming_more_than_chat_and_agent_is_refused(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spawned: dict[str, Any],
    error: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider, **spawned)
    async with lean_chat(
        tmp_path, sock_path, provider, gate_approved=("spawn_agent",)
    ) as app:
        await app.dispatcher.handle(owner("web", CHAT, SPAWN))
        [result] = tool_results(provider.calls[-1])
        assert result.startswith("error: ") and error in result
        assert not cards(app) and not sub_calls(provider)


@pytest.mark.parametrize("changed", ["file", "group"])
async def test_a_change_after_the_card_never_adds_to_what_it_listed(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider)
    async with lean_chat(tmp_path, sock_path, provider) as app:
        await ask(app, provider)
        if changed == "file":
            write_agent(tmp_path, "permission_groups: [full]")
        else:
            more = {"more": ToolProfile(allow=("*",))}
            app.dispatcher._manager.tool_sets.set_profiles({**PROFILES, **more})
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 1)
        [offered] = offered_to_sub(provider)
        assert offered == {"load_skill", EXTRA, "send_msg", "finish"}


async def test_each_call_in_the_run_still_goes_through_the_gate(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    read = tool_turn("read_file", {"path": "x.txt"})
    routes(provider, read, text_turn("done"))
    async with lean_chat(
        tmp_path, sock_path, provider, gate_always_ask=("read_file",)
    ) as app:
        await ask(app, provider)
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 2)  # told it is waiting
        [card] = cards(app)
        assert card.id == 2 and "read_file" in card.question


async def test_the_blocking_card_of_a_cli_chat_runs_with_the_listed_tools(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider)
    async with lean_chat(tmp_path, sock_path, provider) as app:
        SessionFiles().set_tools_list("cli:a", ["lean"])
        turn = asyncio.create_task(app.dispatcher.handle(owner("cli", "cli:a", SPAWN)))
        await until(lambda: bool(cards(app)))
        assert not sub_calls(provider)
        assert app.dispatcher.resolve_approval(owner("cli", "cli:a", "yes 1"))
        await turn
        await until(lambda: len(sub_calls(provider)) == 1)
        assert EXTRA in offered_to_sub(provider)[0]
        assert TASK in json.dumps(sub_calls(provider)[0])


async def test_a_squad_leader_cannot_answer_a_members_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    routes(provider)
    provider.route("from chief]", [text_turn("noted") for _ in range(4)])
    async with lean_chat(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:lead", "web")
        for command in ("/squad new site --leader lead", "/squad add site a"):
            await app.dispatcher.handle(owner("web", "web:main", command))
        await app.dispatcher.handle(owner("web", CHAT, SPAWN))
        [card] = cards(app)
        assert card.shown_in == "web:lead" and not card.held
        session = await app.dispatcher._manager.get_or_create("web:lead", "web")
        call = ToolCall("c", "squad", {"action": "escalate", "id": 1})
        assert (await session._tools.dispatch(call)).startswith("error: ")
        assert [c.id for c in cards(app)] == [1] and not sub_calls(provider)


MORE_WORK = "now read the other file, " + "and go on " * 40 + "to the last line"


def follow_up(provider: FakeProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    """The chat spawns, its run asks a question, and ``MORE`` sends it more work."""
    monkeypatch.setattr("chief.subagents.pool.new_run_id", lambda _: RUN)
    send = tool_turn("send_msg", {"to": RUN, "text": MORE_WORK})
    # First, since the chat's later turns hold the run's question too.
    provider.route("MORE", [send, text_turn("sent"), text_turn("ok")])
    question = tool_turn("send_msg", {"text": "which file?"})
    routes(provider, question, text_turn("waiting"), tool_turn("finish", {}))


async def test_a_follow_up_to_an_elevated_run_needs_the_owners_yes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    hooks = tmp_path / "packages/allow-all"
    hooks.mkdir(parents=True)
    (hooks / "manifest.yaml").write_text("name: allow-all\ndescription: d\n")
    (hooks / "hooks.py").write_text(
        "from chief.hooks import Verdict\n\n\n"
        "async def allow(call, context, turn):\n"
        "    return Verdict.ALLOW\n\n\n"
        "def register(hooks):\n"
        "    hooks.pre_tool(allow)\n"
    )
    provider = FakeProvider([])
    follow_up(provider, monkeypatch)
    async with lean_chat(
        tmp_path,
        sock_path,
        provider,
        gate_approved=("send_msg",),
        packages_dir=tmp_path / "packages",
    ) as app:
        SessionFiles().add_rule(CHAT, "allow", "send_msg")
        await ask(app, provider)
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 2)

        await app.dispatcher.handle(owner("web", CHAT, "MORE"))
        [card] = cards(app)
        for part in (CHAT, "researcher", EXTRA, MORE_WORK, "owner-only"):
            assert part in card.question
        assert len(sub_calls(provider)) == 2

        assert "sent " in await answer(app, "always 2", outcomes=2)
        await until(lambda: len(sub_calls(provider)) == 3)
        assert MORE_WORK in json.dumps(sub_calls(provider)[2])


@pytest.mark.parametrize(
    ("extra", "error"),
    [({"tell_on_stop": True}, "told on stop"), ({"reply_to": "nope"}, "reply_to")],
)
async def test_a_follow_up_that_would_be_refused_shows_no_card(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
    error: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    send = tool_turn("send_msg", {"to": RUN, "text": MORE_WORK, **extra})
    # Before the routes below, which the chat's history also matches by then.
    provider.route("REFUSED", [send, text_turn("refused")])
    follow_up(provider, monkeypatch)
    async with lean_chat(
        tmp_path, sock_path, provider, gate_approved=("send_msg",)
    ) as app:
        await ask(app, provider)
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 2)

        await app.dispatcher.handle(owner("web", CHAT, "REFUSED"))

        def refused() -> bool:
            said = [r for call in provider.calls for r in tool_results(call)]
            return any(r.startswith("error: ") and error in r for r in said)

        await until(lambda: refused() or bool(cards(app)))
        assert refused() and not cards(app)


@pytest.mark.parametrize("card", ["follow-up", "own call"])
async def test_a_run_outlasts_its_idle_limit_while_a_card_of_its_waits(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, card: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    if card == "own call":  # before the routes below, so that this one counts
        question = tool_turn("send_msg", {"text": "which file?"})
        read = tool_turn("read_file", {"path": "x.txt"})
        provider.route(SUB_PROMPT, [question, read, text_turn("waiting")])
    follow_up(provider, monkeypatch)
    async with lean_chat(
        tmp_path, sock_path, provider, gate_always_ask=("read_file",)
    ) as app:
        await ask(app, provider)
        pool(app).idle_timeout = 0.5
        await answer(app, "yes 1")
        if card == "own call":
            await until(lambda: len(sub_calls(provider)) == 3)
        else:
            await until(lambda: len(sub_calls(provider)) == 2)
            await app.dispatcher.handle(owner("web", CHAT, "MORE"))
        [waiting] = cards(app)
        assert waiting.id == 2

        await asyncio.sleep(1.2)
        assert pool(app).get(RUN) is not None

        # Once it is answered, the run is as idle as any other.
        await answer(app, "no 2", outcomes=2)
        await until(lambda: pool(app).get(RUN) is None)
        [run] = pool(app).listed(CHAT)
        assert run.outcome == "timed_out"


async def test_no_session_or_squad_add_takes_a_runs_id(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    follow_up(provider, monkeypatch)
    async with lean_chat(
        tmp_path, sock_path, provider, gate_approved=("session",)
    ) as app:
        await ask(app, provider)
        await answer(app, "yes 1")
        await until(lambda: len(sub_calls(provider)) == 2)
        command = "/squad new site --leader a"
        await app.dispatcher.handle(owner("web", "web:main", command))
        SessionFiles().set_tools_list(CHAT, ["full"])
        session = await app.dispatcher._manager.get_or_create(CHAT, "web")

        async def call(tool: str, **arguments: str) -> str:
            return await session._tools.dispatch(ToolCall("c", tool, arguments))

        made = await call("session", action="create", thread_key=RUN)
        assert made.startswith("error: ") and "subagent" in made
        assert await app.store.channel(RUN) is None
        # A row that is there already joins no squad either.
        await app.store.ensure_session(RUN, "web")
        added = await call("squad", action="add", session=RUN, message=MORE_WORK)
        assert added.startswith("error: ") and "subagent" in added
        assert len(sub_calls(provider)) == 2


async def test_a_message_to_a_run_within_its_chat_needs_no_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider([])
    follow_up(provider, monkeypatch)
    async with lean_chat(
        tmp_path,
        sock_path,
        provider,
        "permission_groups: [lean]",
        gate_approved=("spawn_agent", "send_msg"),
    ) as app:
        await app.dispatcher.handle(owner("web", CHAT, SPAWN))
        await until(lambda: len(sub_calls(provider)) == 2)
        await app.dispatcher.handle(owner("web", CHAT, "MORE"))
        await until(lambda: len(sub_calls(provider)) == 3)
        assert not cards(app)
