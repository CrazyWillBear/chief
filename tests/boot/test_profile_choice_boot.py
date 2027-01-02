"""Chief names a model profile for a subagent or a squad member, in a booted daemon."""

import json
from pathlib import Path
from typing import Any

from chief.boot.app import App
from chief.config import ProfileSpec
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner, running, settled

PROFILES = {
    "Everyday": ProfileSpec("day/model", "low"),
    "Deep": ProfileSpec("deep/model", "high"),
}
HELPER = """---
name: helper
description: helps
permission_groups: [readonly]
{model}---
HELPER-PROMPT
"""


def _overrides(tmp_path: Path, model: str = "") -> dict[str, Any]:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "helper.md").write_text(HELPER.format(model=model))
    return {
        "agents_dir": agents,
        "model_profiles": PROFILES,
        "default_profile": "Everyday",
        "models": {"default": "day/model"},
        "gate_approved": ("spawn_agent", "squad", "session"),
        "typesafe_screen_tools": ("nothing",),
    }


def _sent(provider: FakeProvider, marker: str) -> list[tuple[str, str | None]]:
    """The model and effort of each request holding ``marker`` in its first two
    messages: the system prompt and the task or first message."""
    return [
        (model, sampling.effort)
        for call, model, sampling in zip(
            provider.calls, provider.models, provider.samplings, strict=True
        )
        if marker in json.dumps(call[:2])
    ]


def _spawn(**extra: str) -> list[Any]:
    return tool_turn("spawn_agent", {"name": "helper", "task": "look", **extra})


async def _say(app: App, text: str, thread: str = "web:lead") -> None:
    await app.dispatcher.handle(owner("web", thread, text))
    await settled(app)


async def _results(app: App, thread: str = "web:lead") -> list[str]:
    messages = await app.store.load(thread)
    return [str(m["content"]) for m in messages if m["role"] == "tool"]


async def test_a_spawned_subagent_runs_on_the_named_profile(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("HELPER-PROMPT", [text_turn("done")] * 2)
    provider.route(
        "SPAWN-IT",
        [
            _spawn(model="Deep", wait=True),  # type: ignore[arg-type]
            _spawn(model="Deep", effort="max", wait=True),  # type: ignore[arg-type]
            _spawn(model="Deeper"),
            text_turn("spawned"),
        ],
    )
    async with running(tmp_path, sock_path, provider, **_overrides(tmp_path)) as (
        app,
        _device,
        _web,
    ):
        await _say(app, "SPAWN-IT")

        assert _sent(provider, "HELPER-PROMPT") == [
            ("deep/model", "high"),
            ("deep/model", "max"),
        ]
        refused = (await _results(app))[-1]
        assert refused.startswith("error: ")
        assert "Everyday" in refused and "Deep" in refused
        specs = {s.name: s.description for s in provider.tool_specs[0]}
        for tool in ("spawn_agent", "squad", "session"):
            assert "Model profiles" in specs[tool] and "Deep" in specs[tool]
        assert app.manager.defaults.profiles == PROFILES


async def test_an_agent_files_profile_that_is_gone_is_said_in_the_result(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("HELPER-PROMPT", [text_turn("done")] * 2)
    provider.route(
        "SPAWN-IT",
        [_spawn(wait=True), text_turn("spawned")],  # type: ignore[arg-type]
    )
    provider.route(
        "AGAIN",
        [_spawn(wait=True), text_turn("spawned")],  # type: ignore[arg-type]
    )
    overrides = _overrides(tmp_path, "model: Deep\n")
    async with running(tmp_path, sock_path, provider, **overrides) as (app, _, _web):
        await _say(app, "SPAWN-IT", "web:one")
        assert "no profile" not in (await _results(app, "web:one"))[-1]

        app.manager.set_profiles({"Everyday": PROFILES["Everyday"]}, "Everyday")
        await _say(app, "AGAIN", "web:two")

        assert _sent(provider, "HELPER-PROMPT") == [
            ("deep/model", "high"),
            ("day/model", "low"),
        ]
        result = (await _results(app, "web:two"))[-1]
        assert "done" in result and "'Deep' is no profile or model now" in result


async def test_a_squad_member_made_with_a_profile_stays_on_it(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("MEMBER-JOB", [text_turn("member ok")] * 4)
    provider.route(
        "MAKE-SQUAD",
        [
            tool_turn("squad", {"action": "create", "name": "site", "lead_self": True}),
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "session": "api",
                    "model": "Deep",
                    "message": "MEMBER-JOB",
                },
            ),
            *[text_turn("lead ok")] * 4,
        ],
    )
    async with running(tmp_path, sock_path, provider, **_overrides(tmp_path)) as (
        app,
        _device,
        _web,
    ):
        await _say(app, "MAKE-SQUAD")
        assert app.manager.files.profile("web:api") == "Deep"
        assert _sent(provider, "MEMBER-JOB")[0] == ("deep/model", "high")

        edited = ProfileSpec("new/model", "max")
        app.manager.set_profiles({**PROFILES, "Deep": edited}, "Everyday")
        before = len(_sent(provider, "MEMBER-JOB"))
        await _say(app, "again", "web:api")

        assert _sent(provider, "MEMBER-JOB")[before:][0] == ("new/model", "max")
