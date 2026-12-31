"""The per-session config PRD (#387) end to end, through the real daemon.

One turn flow through ``build_app``: a turn assembles the tagged system message
and the ephemeral hook block; ``/model`` and ``/model-global`` write the
per-thread ``Settings.yaml``; a skill added mid-session reaches the next turn;
``spawn_agent`` runs a subagent on the overridden model and tools. Only the model
provider is faked (``FakeProvider``). Messages go through ``Dispatcher.handle`` on
``web:`` threads, the same entry the socket adapter calls; the socket itself
names every thread ``cli:<x>``, so it cannot reach ``web:a``.
"""

import asyncio
import json
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.boot.hooks import build_hooks as real_build_hooks
from chief.home import code_dir
from chief.hooks import TurnContext
from chief.hooks.runner import HOOK_HEADER
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import INSTRUCTIONS_FILE
from chief.provider.anthropic_wire import to_anthropic_request
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    disk_settings,
    text_turn,
    tool_turn,
)
from tests.peers.test_peers import owner, running
from tests.subagents.test_skills_subagents import write_skill

GLOBAL_NOTE = "GLOBAL-NOTE"
SOUL_NOTE = "SOUL-NOTE"
SESSION_NOTE = "SESSION-NOTE"
RECALL_BODY = "RECALL-BODY"
BOOT_BODY = "BOOT-BODY"
# Opens general.md's body only, so a route on it catches the subagent alone.
GENERAL_MARKER = "You are the general-purpose agent"
# No screen backend in tests, so spawn_agent's result would be withheld.
SPAWN_PASSES: dict[str, Any] = {"typesafe_screen_tools": ("shell", "mcp_*")}
RECALL_BLOCK = f'<hook source="recall">\n{HOOK_HEADER}\n{RECALL_BODY}\n</hook>'
BOOT_BLOCK = f'<hook source="boot">\n{HOOK_HEADER}\n{BOOT_BODY}\n</hook>'


async def recall(turn: TurnContext) -> str:
    return RECALL_BODY


async def boot_context(turn: TurnContext) -> str:
    return BOOT_BODY


def wrap_build_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register a test package's pre_turn and session_start on the real registry."""

    def with_test_hooks(*args: Any, **kwargs: Any) -> Any:
        hooks, classifier, screen = real_build_hooks(*args, **kwargs)
        hooks.register_pre_turn("recall", recall)
        hooks.register_session_start("boot", boot_context)
        return hooks, classifier, screen

    monkeypatch.setattr("chief.boot.app.build_hooks", with_test_hooks)


@dataclass
class Daemon:
    app: App
    web: CapturingAdapter
    provider: FakeProvider


@asynccontextmanager
async def e2e_daemon(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: FakeProvider,
    **overrides: Any,
) -> AsyncIterator[Daemon]:
    # Relative paths (Soul.md, Instructions.md, config.yaml) all land in tmp_path.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("chief.skills.SKILLS_POLL_SECONDS", 0.01)
    wrap_build_hooks(monkeypatch)
    memory = tmp_path / "data" / "memory"
    memory.mkdir(parents=True)
    (memory / "Instructions.md").write_text(GLOBAL_NOTE)
    (memory / "Soul.md").write_text(SOUL_NOTE)
    skills = tmp_path / "skills"
    write_skill(skills, "greet", "Greet someone warmly.")
    agents = tmp_path / "agents"
    agents.mkdir()
    shutil.copy(code_dir() / "core-agents" / "general.md", agents / "general.md")
    async with running(
        tmp_path, sock_path, provider, skills_dir=skills, agents_dir=agents, **overrides
    ) as (app, _device, web):
        yield Daemon(app, web, provider)


async def write_session_instructions(d: Daemon, thread: str, text: str) -> None:
    # The row first: a chat being made starts with empty files.
    await d.app.store.ensure_session(thread, "web")
    session_dir(thread).mkdir(parents=True, exist_ok=True)
    (session_dir(thread) / INSTRUCTIONS_FILE).write_text(text)


async def say(d: Daemon, thread: str, text: str) -> str:
    """Send one owner message on a web thread; return the replies it produced.

    Web never gets a command answer on the adapter; it reaches only the thread's
    ``command`` hub frame, so a watcher on the thread collects those. Turn replies
    arrive on the web adapter.
    """
    sent = len(d.web.sent)
    watcher = d.app.hub.listen(thread)
    try:
        await d.app.dispatcher.handle(owner("web", thread, text))
        answers = [str(f["text"]) for f in drain(watcher) if f.get("type") == "command"]
    finally:
        d.app.hub.drop(watcher)
    replies = [
        reply
        for to, reply in d.web.sent[sent:]
        if to == thread and not reply.startswith("⚙")
    ]
    return "\n".join([*answers, *replies])


def drain(queue: asyncio.Queue[Any]) -> list[Any]:
    frames = []
    while not queue.empty():
        frames.append(queue.get_nowait())
    return frames


async def turn_until(
    d: Daemon, check: Callable[[str], bool], thread: str = "web:a"
) -> str:
    """Run turns until the system message the model was sent passes ``check``.

    The skills poll is asynchronous, so the first turn after an edit may still
    carry the old index; each retry is a real turn, so the wait is on what the
    model gets.
    """
    async with asyncio.timeout(5):
        while True:
            await say(d, thread, "hi")
            system: str = d.provider.calls[-1][0]["content"]
            if check(system):
                return system
            await asyncio.sleep(0.01)


async def until(predicate: Callable[[], bool]) -> None:
    async def loop() -> None:
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(loop(), timeout=5)


def web_text(d: Daemon, thread: str) -> str:
    """Everything the web adapter sent to one thread, joined."""
    return "\n".join(text for to, text in d.web.sent if to == thread)


def live_runs(d: Daemon) -> list[Any]:
    assert d.app.peers is not None
    return d.app.peers.pool.live()


async def test_session_turn_assembles_tagged_prompt_and_ephemeral_hook(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([text_turn("first"), text_turn("second")])
    async with e2e_daemon(tmp_path, sock_path, monkeypatch, provider) as d:
        await write_session_instructions(d, "web:a", SESSION_NOTE)
        assert await say(d, "web:a", "/model vendor/x") == (
            "model set to vendor/x for this thread"
        )
        assert await say(d, "web:a", "hi") == "first"
        system: str = provider.calls[-1][0]["content"]
        assert system.startswith("You are chief")
        sections = [
            system.index(f"<{tag}>")
            for tag in ("soul", "instructions", "session_instructions", "skills")
        ]
        assert sections == sorted(sections)
        assert system.rstrip().endswith("</skills>")
        assert (
            f"<session_instructions>\n{SESSION_NOTE}\n</session_instructions>" in system
        )
        # HOOK_NOTE in the base prompt names the tag, so test the block itself.
        assert HOOK_HEADER not in system and RECALL_BODY not in system

        first = provider.calls[-1]
        # The saved session_start block sits right after the system message.
        assert first[1]["role"] == "user" and BOOT_BLOCK in first[1]["content"]
        assert first[-2] == {"role": "user", "content": RECALL_BLOCK}
        assert first[-1] == {"role": "user", "content": "--- turn 1 ---\nhi"}

        assert await say(d, "web:a", "again") == "second"
        second = provider.calls[-1]
        user_texts = [m["content"] for m in second if m["role"] == "user"]
        assert sum(BOOT_BLOCK in text for text in user_texts) == 1
        assert sum(RECALL_BLOCK in text for text in user_texts) == 1
        history = await d.app.store.load("web:a")
        assert any(BOOT_BODY in str(m["content"]) for m in history)
        assert not any(RECALL_BODY in str(m["content"]) for m in history)

        for call, model in zip(provider.calls, provider.models, strict=True):
            body = to_anthropic_request(model, call, [], max_tokens=10)
            assert (
                HOOK_HEADER not in body["system"] and RECALL_BODY not in body["system"]
            )
        body = to_anthropic_request(provider.models[-1], second, [], max_tokens=10)
        last = body["messages"][-1]
        assert last["role"] == "user"
        assert [block["text"] for block in last["content"]] == [
            RECALL_BLOCK,
            "--- turn 2 ---\nagain",
        ]

        assert provider.models[-1] == "vendor/x"
        assert disk_settings("web:a") == {"model": "vendor/x"}


async def test_a_skill_added_mid_session_is_listed_next_turn(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([text_turn("ok") for _ in range(100)])
    async with e2e_daemon(tmp_path, sock_path, monkeypatch, provider) as d:
        before = await turn_until(d, lambda system: "- greet:" in system)
        assert "- newskill:" not in before
        write_skill(tmp_path / "skills", "newskill", "Does a new thing.")
        added = await turn_until(
            d, lambda system: "- newskill: Does a new thing." in system
        )
        assert added.rstrip().endswith("</skills>")


async def test_model_global_moves_default_threads_and_lists_pinned_ones(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([text_turn("b0"), text_turn("b"), text_turn("a")])
    async with e2e_daemon(tmp_path, sock_path, monkeypatch, provider) as d:
        await say(d, "web:a", "/model vendor/x")
        # web:b goes live on the old default before the switch, so the switch has
        # to reach a session that already exists, not only a fresh one.
        assert await say(d, "web:b", "hi") == "b0"
        assert provider.models[0] != "vendor/y"
        reply = await say(d, "web:a", "/model-global vendor/y")
        assert "default model set to vendor/y" in reply
        assert "- web:a: vendor/x" in reply
        assert await say(d, "web:b", "hi") == "b"
        assert await say(d, "web:a", "hi") == "a"
        assert provider.models[1:] == ["vendor/y", "vendor/x"]
        assert "vendor/y" in (tmp_path / "config.yaml").read_text()


# The subagent's readonly tools: every read_only spec the parent has, minus the
# subagent-never set, plus the two a subagent always gets (send_msg, finish).
SUB_READONLY = {
    "read_file",
    "load_skill",
    "approval_result",
    "send_msg",
    "finish",
}


async def test_the_default_effort_reaches_chats_members_and_subagents_on_its_model(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([])
    hold = asyncio.Event()  # parked until the spawn turn has answered
    provider.route(GENERAL_MARKER, [text_turn("general: 42")], hold=hold)
    provider.route("from subagent", [text_turn("the parent got it")])
    provider.route("MEMBER-GO", [text_turn("member here")])
    provider.route("HAIKU-GO", [text_turn("haiku here")])
    spawn = tool_turn("spawn_agent", {"task": "dig"})
    provider.route("LEADER-GO", [spawn, text_turn("spawned it")])
    async with e2e_daemon(
        tmp_path, sock_path, monkeypatch, provider, default_effort="high"
    ) as d:

        def asked(marker: str) -> set[str | None]:
            """The efforts asked for by the calls that carry ``marker``."""
            pairs = zip(provider.calls, provider.samplings, strict=True)
            return {s.effort for call, s in pairs if marker in json.dumps(call)}

        assert await say(d, "web:lead", "LEADER-GO") == "spawned it"
        hold.set()
        await until(lambda: "the parent got it" in web_text(d, "web:lead"))
        await say(d, "web:lead", "/squad new site --leader lead")
        await say(d, "web:lead", "/session new job --squad site --message MEMBER-GO")
        await until(lambda: "member here" in web_text(d, "web:job"))
        await say(d, "web:other", "/model vendor/haiku")
        assert await say(d, "web:other", "HAIKU-GO") == "haiku here"

        assert asked("LEADER-GO") == {"high"}
        assert asked(GENERAL_MARKER) == {"high"}
        assert asked("MEMBER-GO") == {"high"}
        assert asked("HAIKU-GO") == {None}


async def test_spawn_agent_with_no_name_applies_overrides(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Subagent first (its own system carries GENERAL_MARKER), then the parent's
    # wake ("from subagent", which also quotes SPAWN-GENERAL), then the spawn.
    # Parked until the spawn turn has answered, so its reply is not overtaken.
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(GENERAL_MARKER, [text_turn("general: 42")], hold=hold)
    provider.route("from subagent", [text_turn("the parent got it")])
    provider.route(
        "SPAWN-GENERAL",
        [
            tool_turn(
                "spawn_agent",
                {
                    "task": "dig into it",
                    "model": "vendor/pick",
                    "effort": "high",
                    "permission_groups": ["readonly"],
                },
            ),
            text_turn("spawned it"),
        ],
    )
    async with e2e_daemon(
        tmp_path, sock_path, monkeypatch, provider, **SPAWN_PASSES
    ) as d:
        await write_session_instructions(d, "web:a", SESSION_NOTE)
        assert await say(d, "web:a", "SPAWN-GENERAL") == "spawned it"
        hold.set()
        await until(lambda: "the parent got it" in web_text(d, "web:a"))
        assert live_runs(d) == []

        parent = next(
            i for i, c in enumerate(provider.calls) if "SPAWN-GENERAL" in json.dumps(c)
        )
        subs = [
            i for i, c in enumerate(provider.calls) if GENERAL_MARKER in json.dumps(c)
        ]
        assert len(subs) == 1
        sub = subs[0]

        # Positive control: the parent sees the soul and the session note.
        parent_system: str = provider.calls[parent][0]["content"]
        assert SOUL_NOTE in parent_system and SESSION_NOTE in parent_system
        # The subagent sees the global instructions only.
        sub_system: str = provider.calls[sub][0]["content"]
        assert f"<instructions>\n{GLOBAL_NOTE}\n</instructions>" in sub_system
        assert SOUL_NOTE not in sub_system and SESSION_NOTE not in sub_system
        assert "<session_instructions>" not in sub_system

        assert provider.models[sub] == "vendor/pick"
        assert provider.samplings[sub].effort == "high"

        # Positive control: the parent has shell, which the readonly subagent lacks.
        parent_tools = {spec.name for spec in provider.tool_specs[parent]}
        sub_tools = {spec.name for spec in provider.tool_specs[sub]}
        assert "shell" in parent_tools and "shell" not in sub_tools
        assert sub_tools == SUB_READONLY
        assert "spawn_agent" not in sub_tools


async def test_clear_keeps_the_session_dir_and_delete_removes_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([text_turn("kept")])
    async with e2e_daemon(tmp_path, sock_path, monkeypatch, provider) as d:
        await write_session_instructions(d, "web:a", SESSION_NOTE)
        await say(d, "web:a", "/model vendor/x")
        assert await say(d, "web:a", "hi") == "kept"
        assert session_dir("web:a").is_dir()

        assert await say(d, "web:a", "/clear") == "cleared this thread's history"
        assert await d.app.store.load("web:a") == []
        assert (session_dir("web:a") / INSTRUCTIONS_FILE).read_text() == SESSION_NOTE
        assert disk_settings("web:a") == {"model": "vendor/x"}

        # /prune from web:main deletes the scratch buffer and keeps web:main.
        assert await say(d, "web:main", "/prune") == "pruned 1 web buffer(s)"
        assert not session_dir("web:a").exists()
