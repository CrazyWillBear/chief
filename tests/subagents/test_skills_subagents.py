"""Skills (SKILL.md, progressive disclosure, /skill invocation) and subagents."""

import asyncio
import os
import shutil
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chief.adapters.base import Message
from chief.agent.mcp_globs import McpGlobs
from chief.agent.model_defaults import ModelDefaults
from chief.agent.tool_sets import ToolSets
from chief.audit import AuditLog
from chief.config import ProfileSpec, ToolProfile
from chief.home import code_dir
from chief.hooks.posttool import PostTool
from chief.persistence.session_files import SessionFiles
from chief.provider.base import Completion, ToolCall, ToolSpec
from chief.skills import Skill, SkillLibrary, register_skill_tools
from chief.subagents import (
    AgentRegistry,
    FilteredTools,
    SubagentScope,
    register_spawn_tool,
)
from chief.subagents.drive import RunDeps
from chief.subagents.passable import PassableGroups
from chief.subagents.pool import SubagentPool
from chief.subagents.tool_filter import ToolFilter, resolve_tool_filter
from chief.tools import Tool, ToolContext, ToolRegistry
from tests.fakes import FakeProvider, text_turn

SKILL_MD = """---
name: greet
description: Greet someone warmly.
---
# Greeting skill

Say hello enthusiastically.
"""

AGENT_MD = """---
name: researcher
description: Reads things and summarizes.
permission_groups: [full]
tools: [echo]
---
You are a focused researcher. Answer tersely.
"""


def make_skills(tmp_path: Path) -> SkillLibrary:
    skill_dir = tmp_path / "skills" / "greet"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL_MD)
    return SkillLibrary(tmp_path / "skills")


def write_skill(skills_dir: Path, name: str, description: str) -> Path:
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(f"---\nname: {name}\ndescription: {description}\n---\nbody\n")
    return skill_file


def _add(skills: Path) -> None:
    write_skill(skills, "wave", "Wave hello.")


def _remove(skills: Path) -> None:
    shutil.rmtree(skills / "greet")


def _resize(skills: Path) -> None:
    write_skill(skills, "greet", "Greet someone very warmly indeed.")


def _edit_at_the_same_size(skills: Path) -> None:
    file = skills / "greet" / "SKILL.md"
    before = file.stat().st_mtime_ns
    file.write_text(SKILL_MD.replace("Greet someone", "Hails someone"))
    os.utime(file, ns=(before, before + 10**9))


def _restore_with_the_old_mtime(skills: Path) -> None:
    # A restored file can carry its old mtime; only the size gives it away.
    stat = (skills / "greet" / "SKILL.md").stat()
    _resize(skills)
    os.utime(skills / "greet" / "SKILL.md", ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.mark.parametrize(
    ("change", "index"),
    [
        (_add, "- greet: Greet someone warmly.\n- wave: Wave hello."),
        (_remove, ""),
        (_resize, "- greet: Greet someone very warmly indeed."),
        (_edit_at_the_same_size, "- greet: Hails someone warmly."),
        (_restore_with_the_old_mtime, "- greet: Greet someone very warmly indeed."),
    ],
    ids=["added", "removed", "resized", "same-size", "old-mtime"],
)
def test_refresh_sees_every_kind_of_change(
    tmp_path: Path, change: Callable[[Path], None], index: str
) -> None:
    library = make_skills(tmp_path)
    assert [library.refresh(), library.refresh()] == [True, False]
    change(tmp_path / "skills")
    assert [library.refresh(), library.refresh()] == [True, False]
    assert library.prompt_lines() == index


def test_restoring_an_older_state_is_a_change_after_a_refresh(tmp_path: Path) -> None:
    library = make_skills(tmp_path)
    skill_file = tmp_path / "skills" / "greet" / "SKILL.md"
    original_bytes, original = skill_file.read_bytes(), skill_file.stat()
    library.refresh()
    write_skill(tmp_path / "skills", "greet", "Greet someone very warmly indeed.")
    assert library.refresh() is True
    skill_file.write_bytes(original_bytes)
    os.utime(skill_file, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert library.refresh() is True
    assert library.refresh() is False
    assert library.prompt_lines() == "- greet: Greet someone warmly."


def test_a_skill_file_that_is_not_utf8_is_skipped_not_fatal(tmp_path: Path) -> None:
    library = make_skills(tmp_path)
    broken = tmp_path / "skills" / "broken" / "SKILL.md"
    broken.parent.mkdir()
    broken.write_bytes(b"\xff\xfe\x80 not utf-8")
    assert library.refresh() is True
    assert library.prompt_lines() == "- greet: Greet someone warmly."
    assert library.refresh() is False
    assert [s.name for s in library.scan()] == ["greet"]


def test_a_missing_root_refreshes_to_an_empty_index(tmp_path: Path) -> None:
    library = SkillLibrary(tmp_path / "nowhere")
    assert library.refresh() is True
    assert library.prompt_lines() == ""
    assert library.refresh() is False


def test_a_skill_file_that_vanishes_mid_scan_is_left_out_of_the_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ghost = tmp_path / "skills" / "ghost" / "SKILL.md"
    monkeypatch.setattr("chief.skills._skill_files", lambda root: [ghost])
    assert SkillLibrary(tmp_path / "skills")._stat_files() == {}


def test_unchanged_refreshes_and_reads_do_not_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = make_skills(tmp_path)
    library.refresh()
    scans = 0
    real_scan = SkillLibrary.scan

    def counting_scan(self: SkillLibrary) -> list[Skill]:
        nonlocal scans
        scans += 1
        return real_scan(self)

    monkeypatch.setattr(SkillLibrary, "scan", counting_scan)
    library.refresh()
    library.prompt_lines()
    assert scans == 0


def test_a_failed_rebuild_is_retried_on_the_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = make_skills(tmp_path)
    library.refresh()
    write_skill(tmp_path / "skills", "wave", "Wave hello.")
    real_render = SkillLibrary._render
    failures = [RuntimeError("disk hiccup")]

    def flaky_render(self: SkillLibrary) -> str:
        if failures:
            raise failures.pop()
        return real_render(self)

    monkeypatch.setattr(SkillLibrary, "_render", flaky_render)
    with pytest.raises(RuntimeError):
        library.refresh()
    assert library.refresh() is True
    assert "- wave: Wave hello." in library.prompt_lines()


MALFORMED = {
    "unclosed": "---\nname: broken\ndescription: d\n",
    "scalar": "---\njust a string\n---\nbody\n",
}


def test_library_skips_malformed_skills(tmp_path: Path) -> None:
    library = make_skills(tmp_path)
    for name, text in MALFORMED.items():
        skill_dir = tmp_path / "skills" / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(text)
    # The index builds itself for a reader that comes before the first refresh.
    assert library.prompt_lines() == "- greet: Greet someone warmly."
    assert [s.name for s in library.scan()] == ["greet"]
    assert library.get("broken") is None


def test_agent_registry_skips_malformed_definitions(tmp_path: Path) -> None:
    agents = make_agents(tmp_path)
    for name, text in MALFORMED.items():
        (tmp_path / "agents" / f"{name}.md").write_text(text)
    assert [d.name for d in agents.scan()] == ["researcher"]
    assert agents.get("broken") is None


# The glob is case-sensitive on Linux, so a skill.md that works on a Mac would
# otherwise vanish in production.
@pytest.mark.parametrize(
    ("filename", "names"),
    [("SKILL.md", ["greet"]), ("skill.md", ["greet"]), ("README.md", [])],
)
def test_only_a_skill_file_in_either_case_is_a_skill(
    tmp_path: Path, filename: str, names: list[str]
) -> None:
    (tmp_path / "greet").mkdir()
    (tmp_path / "greet" / filename).write_text(SKILL_MD)
    assert [s.name for s in SkillLibrary(tmp_path).scan()] == names


async def test_load_skill_tool_returns_the_body(tmp_path: Path) -> None:
    registry = ToolRegistry()
    register_skill_tools(registry, make_skills(tmp_path))
    body = await registry.dispatch(
        ToolCall(id="1", name="load_skill", arguments={"name": "greet"})
    )
    assert "Say hello enthusiastically." in body
    missing = await registry.dispatch(
        ToolCall(id="2", name="load_skill", arguments={"name": "nope"})
    )
    assert missing == "error: no skill named 'nope'"


async def test_slash_skill_rewrites_the_turn(tmp_path: Path) -> None:
    from chief.commands import CommandSet

    library = make_skills(tmp_path)
    commands = CommandSet(None, None, None, None, skills=library)  # type: ignore[arg-type]
    message = Message(
        channel="cli", sender="owner", thread_key="cli:t", text="/greet Alice"
    )
    outcome = await commands.run(message)
    assert isinstance(outcome, Message)
    assert "Say hello enthusiastically." in outcome.text
    assert "Arguments: Alice" in outcome.text
    assert outcome.thread_key == "cli:t"


def make_agents(tmp_path: Path) -> AgentRegistry:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "researcher.md").write_text(AGENT_MD)
    return AgentRegistry(agents_dir)


def echo_registry() -> ToolRegistry:
    async def echo(text: str) -> str:
        return f"echo: {text}"

    async def hidden() -> str:
        return "secret"

    registry = ToolRegistry()
    registry.register(
        Tool(
            ToolSpec(
                name="echo",
                description=".",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                },
            ),
            echo,
        )
    )
    registry.register(
        Tool(ToolSpec(name="hidden", description=".", parameters={}), hidden)
    )
    return registry


def test_agent_registry_parses_frontmatter(tmp_path: Path) -> None:
    agents = make_agents(tmp_path)
    definition = agents.get("researcher")
    assert definition is not None
    assert definition.tools == ("echo",)
    assert definition.system_prompt.startswith("You are a focused researcher.")


def test_agent_registry_reads_effort_and_its_yaml_off(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    # A bare `off` is YAML's boolean False; it must still mean "send none".
    for name, effort in (
        ("a-high", "effort: high"),
        ("b-off", "effort: off"),
        ("c-plain", ""),
    ):
        (agents_dir / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: d\n{effort}\n---\nGo.\n"
        )
    efforts = {d.name: d.effort for d in AgentRegistry(agents_dir).scan()}
    assert efforts == {"a-high": "high", "b-off": "off", "c-plain": None}


def test_a_readme_among_the_agents_is_passed_over_without_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "README.md").write_text("# Agents\n\nHow to write one.\n")
    agents = AgentRegistry(tmp_path)

    assert agents.scan() == []
    assert agents.using("mine") == {}
    assert caplog.text == ""


@pytest.mark.parametrize(
    "bad",
    [b"\xff\xfe\x80", b"no frontmatter", b"---\n[unclosed\n---\nbody"],
    ids=["not-utf8", "no-head", "bad-yaml"],
)
def test_one_bad_agent_file_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: bytes
) -> None:
    agents = make_agents(tmp_path)
    bad_file = tmp_path / "agents" / "a-bad.md"
    bad_file.write_bytes(bad)
    assert [d.name for d in agents.scan()] == ["researcher"]
    assert str(bad_file) in caplog.text


async def test_filtered_tools_hides_and_blocks(tmp_path: Path) -> None:
    filtered = FilteredTools(echo_registry(), (only("echo"),))
    assert [s.name for s in filtered.specs()] == ["echo"]
    blocked = await filtered.dispatch(ToolCall(id="1", name="hidden", arguments={}))
    assert blocked == "error: tool 'hidden' not allowed for this agent"


DEFAULT_MODEL = "default-model"


def spawn_registry(
    tmp_path: Path,
    provider: FakeProvider,
    post_tool: PostTool | None = None,
    model_aliases: frozenset[str] = frozenset(),
    tool_profiles: dict[str, ToolProfile] | None = None,
) -> ToolRegistry:
    """A registry with spawn_agent over a real pool whose runs get the echo
    tools (ungated here; the gated path is covered in test_subagents_async)."""
    registry = echo_registry()
    files = SessionFiles(tmp_path / "chats")
    groups = PassableGroups(
        ToolSets(files, tool_profiles or {}),
        registry.specs,
        lambda channel, thread: True,
        lambda: McpGlobs(files),
    )
    deps = RunDeps(
        provider, lambda: DEFAULT_MODEL, asyncio.Semaphore(2), post_tool=post_tool
    )
    pool = SubagentPool(
        deps,
        lambda parent, channel, run: registry,
        AsyncMock(),
        AuditLog(tmp_path / "audit.jsonl"),
        60.0,
        lambda: "",
    )
    register_spawn_tool(
        registry,
        make_agents(tmp_path),
        pool,
        check_model=partial(
            ModelDefaults(
                {"Everyday": ProfileSpec(DEFAULT_MODEL)}, "Everyday"
            ).check_name,
            aliases=model_aliases,
        ),
        groups=groups,
    )
    return registry


CONTEXT = ToolContext("cli:parent", "cli")


async def test_filtered_tools_always_lets_a_subagent_reach_its_parent() -> None:
    registry = echo_registry()
    registry.register(
        Tool(ToolSpec(name="send_msg", description=".", parameters={}), _ok)
    )
    filtered = FilteredTools(registry, (only("echo"),), subagent=True)
    assert [s.name for s in filtered.specs()] == ["echo", "send_msg"]
    assert [s.name for s in FilteredTools(registry, (only("echo"),)).specs()] == [
        "echo"
    ]


async def _ok() -> str:
    return "ok"


def only(*names: str) -> ToolFilter:
    return resolve_tool_filter([], names, (), {})


async def test_filtered_tools_layers_admit_only_what_every_layer_admits() -> None:
    registry = echo_registry()
    for name in ("send_msg", "restart"):
        registry.register(
            Tool(ToolSpec(name=name, description=".", parameters={}), _ok)
        )
    wide = resolve_tool_filter([], ("echo", "hidden", "restart"), (), {})
    narrow = resolve_tool_filter([], (), ("hidden",), {})
    filtered = FilteredTools(registry, (wide, narrow), subagent=True)
    # send_msg is always admitted, restart never, whatever the layers say.
    assert [s.name for s in filtered.specs()] == ["echo", "send_msg"]
    refused = await filtered.dispatch(ToolCall(id="1", name="hidden", arguments={}))
    assert refused == "error: tool 'hidden' not allowed for this agent"


async def test_a_subagent_can_never_restart_the_daemon_or_act_for_a_squad() -> None:
    # A detached run has no turn boundary to fire the restart at: request()
    # would close turn admission and nothing would ever exec — a wedge.
    # A member speaks for its own work, so its subagents get no squad tool.
    registry = echo_registry()
    for name in ("restart", "reload", "update", "squad"):
        registry.register(
            Tool(ToolSpec(name=name, description=".", parameters={}), _ok)
        )
    filtered = FilteredTools(registry, (), subagent=True)
    assert [s.name for s in filtered.specs()] == ["echo", "hidden"]
    for name in ("restart", "reload", "update", "squad"):
        refused = await filtered.dispatch(ToolCall(id="1", name=name, arguments={}))
        assert refused == f"error: tool '{name}' not allowed for this agent"
    allowlisted = FilteredTools(registry, (only("restart", "squad"),), subagent=True)
    assert allowlisted.specs() == []


async def test_subagent_scope_hands_the_run_context_only_where_it_is_needed() -> None:
    contexts: list[ToolContext | None] = []

    async def whoami(context: ToolContext | None = None) -> str:
        contexts.append(context)
        return context.thread_key if context is not None else "none"

    registry = ToolRegistry()
    for name in ("mcp_srv_whoami", "send_msg", "shell", "native_whoami"):
        registry.register(
            Tool(
                ToolSpec(name=name, description=".", parameters={}),
                whoami,
                wants_context=True,
            )
        )
    scope = SubagentScope(registry)
    run = ToolContext("+15551234567", "imessage", subagent="sub:+15551234567:abc")
    seen = [
        await scope.dispatch(ToolCall(id="1", name=n, arguments={}), run)
        for n in ("mcp_srv_whoami", "send_msg", "shell", "native_whoami")
    ]
    assert seen == ["+15551234567"] * 3 + ["none"]
    # A network grant reaches a native tool without the parent's thread.
    granted = replace(run, network_cwd="/w")
    for name in ("native_whoami", "send_msg"):
        await scope.dispatch(ToolCall(id="1", name=name, arguments={}), granted)
    assert contexts[-2:] == [ToolContext("", "", network_cwd="/w"), granted]


async def test_spawn_agent_screens_sub_session_tool_results(tmp_path: Path) -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "notes"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("summary")]
    )
    screened: list[str] = []

    async def post_tool(tool_call: ToolCall, result: str) -> str:
        screened.append(tool_call.name)
        return f"[screened] {result}"

    registry = spawn_registry(tmp_path, provider, post_tool)
    await registry.dispatch(
        ToolCall(
            id="1",
            name="spawn_agent",
            arguments={"name": "researcher", "task": "t", "wait": True},
        ),
        CONTEXT,
    )
    assert screened == ["echo"]
    assert provider.calls[1][-1]["content"].startswith("[screened]")


async def test_spawn_agent_wait_returns_the_final_answer(tmp_path: Path) -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "notes"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("summary: notes")]
    )
    registry = spawn_registry(tmp_path, provider)
    result = await registry.dispatch(
        ToolCall(
            id="1",
            name="spawn_agent",
            arguments={
                "name": "researcher",
                "task": "summarize my notes",
                "wait": True,
            },
        ),
        CONTEXT,
    )
    assert result == "summary: notes"
    system = provider.calls[0][0]
    assert "You are a focused researcher." in system["content"]
    # The subagent never sees spawn_agent (no recursion), but gets finish.
    names = [spec.name for spec in provider.tool_specs[0]]
    assert "spawn_agent" not in names and "finish" in names
    unknown = await registry.dispatch(
        ToolCall(id="2", name="spawn_agent", arguments={"name": "ghost", "task": "x"}),
        CONTEXT,
    )
    assert unknown.startswith("error: no agent named 'ghost' (known: researcher)")


async def test_spawn_with_no_name_runs_the_seeded_general_agent(tmp_path: Path) -> None:
    provider = FakeProvider([text_turn("done")])
    registry = spawn_registry(tmp_path, provider)
    shutil.copyfile(
        code_dir() / "core-agents/general.md", tmp_path / "agents/general.md"
    )
    result = await registry.dispatch(
        ToolCall(id="1", name="spawn_agent", arguments={"task": "t", "wait": True}),
        CONTEXT,
    )
    assert result == "done"
    general = AgentRegistry(tmp_path / "agents").get("general")
    assert general is not None
    assert general.system_prompt in provider.calls[0][0]["content"]


async def test_spawn_with_no_name_and_no_general_lists_known_agents(
    tmp_path: Path,
) -> None:
    registry = spawn_registry(tmp_path, FakeProvider([]))
    result = await registry.dispatch(
        ToolCall(id="1", name="spawn_agent", arguments={"task": "x"}), CONTEXT
    )
    assert result.startswith("error: no agent named 'general' (known: researcher)")


PINNED_MD = """---
name: pinned
description: Runs on a pinned model and effort.
model: a/b
effort: low
permission_groups: [full]
---
You are pinned. Answer tersely.
"""


def spawn_call(**arguments: object) -> ToolCall:
    return ToolCall(
        id="1",
        name="spawn_agent",
        arguments={"task": "t", "wait": True, **arguments},
    )


@pytest.mark.parametrize(
    ("arguments", "model", "effort"),
    [
        ({"name": "researcher"}, DEFAULT_MODEL, None),
        ({"name": "researcher", "model": "x", "effort": "high"}, "x", "high"),
        ({"name": "pinned"}, "a/b", "low"),
        ({"name": "pinned", "model": "x/y"}, "x/y", "low"),
        ({"name": "pinned", "effort": "high"}, "a/b", "high"),
    ],
)
async def test_spawn_call_beats_agent_file_beats_default(
    tmp_path: Path, arguments: dict[str, str], model: str, effort: str | None
) -> None:
    provider = FakeProvider([text_turn("ok")])
    registry = spawn_registry(tmp_path, provider, model_aliases=frozenset({"x"}))
    (tmp_path / "agents" / "pinned.md").write_text(PINNED_MD)
    assert await registry.dispatch(spawn_call(**arguments), CONTEXT) == "ok"
    assert provider.models == [model]
    assert provider.samplings[0].effort == effort


async def test_an_unknown_spawn_model_is_refused_before_any_run(
    tmp_path: Path,
) -> None:
    provider = FakeProvider([])
    registry = spawn_registry(tmp_path, provider, model_aliases=frozenset({"x"}))
    for bad in ("bogus", "   "):
        result = await registry.dispatch(
            spawn_call(name="researcher", model=bad), CONTEXT
        )
        assert result.startswith("error: ")
    assert provider.models == []
    listing = await registry.dispatch(
        ToolCall(id="2", name="spawn_agent", arguments={"action": "list"}), CONTEXT
    )
    assert listing == "no subagents running"


@pytest.mark.parametrize(
    ("line", "changed"),
    [
        ("tool_profile: mine", 'tool_profile: "yes"'),
        ("tool_profile: 'mine'  # why", 'tool_profile: "yes"  # why'),
        ('tool_profile:   "mine" # a: mine', 'tool_profile: "yes" # a: mine'),
        ("tool_profile: mine\r", 'tool_profile: "yes"\r'),
        ("tool_profile: >-\n  mine", 'tool_profile: "yes"'),
        ("permission_groups: [mine]  # why", 'permission_groups: ["yes"]  # why'),
        ("permission_groups:\n  - mine  # why", 'permission_groups: ["yes"]  # why'),
    ],
)
def test_an_agent_files_group_is_changed_and_nothing_else(
    tmp_path: Path, line: str, changed: str
) -> None:
    path = tmp_path / "a.md"
    text = (
        f"---\nname: helper\n{line}\ntools: [x]  # mine\n---\nUse tool_profile: mine\n"
    )
    path.write_bytes(text.encode())
    path.chmod(0o640)
    (tmp_path / "b.md").write_text("---\nname: b\n---\nhi\n")
    agents = AgentRegistry(tmp_path)
    assert list(agents.using("mine")) == [path]

    agents.set_groups(path, ["yes"])

    assert agents.using("mine") == {}
    assert agents.using("yes")[path].permission_groups == ("yes",)
    assert path.read_bytes().decode() == text.replace(line, changed, 1)
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize(
    "written",
    [
        "permission_groups: [mine, readonly, notes]  # why",
        "permission_groups:\n- mine\n- readonly\n- notes  # why",
        "permission_groups:\n  - mine\n  # between\n  - readonly\n  - notes  # why",
    ],
)
def test_an_agent_file_may_name_several_groups(tmp_path: Path, written: str) -> None:
    path = tmp_path / "a.md"
    path.write_text(f"---\n{written}\nname: helper\n---\nhi\n")
    agents = AgentRegistry(tmp_path)
    assert list(agents.using("readonly")) == list(agents.using("notes")) == [path]

    agents.set_groups(path, ["readonly", "a, b"])

    assert path.read_text() == (
        '---\npermission_groups: ["readonly", "a, b"]  # why\nname: helper\n---\nhi\n'
    )


def test_a_file_with_another_mistake_still_counts_as_using_its_groups(
    tmp_path: Path,
) -> None:
    path = tmp_path / "a.md"
    path.write_text("---\npermission_groups: [mine]\ntools: 3\n---\nhi\n")
    [definition] = AgentRegistry(tmp_path).using("mine").values()
    assert definition.invalid


def test_an_agent_file_whose_group_cannot_be_changed_is_left_alone(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared.md"
    shared.write_text("---\ntool_profile: &g mine\ndescription: *g\n---\nhi\n")
    link = tmp_path / "link.md"
    target = tmp_path / "target.txt"
    target.write_text("---\nname: b\ntool_profile: mine\n---\nhi\n")
    link.symlink_to(target)
    agents = AgentRegistry(tmp_path)

    for path in (shared, link):
        before = path.read_text()
        with pytest.raises(OSError, match=path.name):
            agents.set_groups(path, ["yours"])
        assert path.read_text() == before
    assert link.is_symlink()


def test_a_skill_or_agent_linked_out_of_its_folder_is_refused(tmp_path: Path) -> None:
    skills, agents = tmp_path / "skills", tmp_path / "agents"
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: out\ndescription: d\n---\nSECRET\n")
    (skills / "out").mkdir(parents=True)
    (skills / "out" / "SKILL.md").symlink_to(outside)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "SKILL.md").write_text(outside.read_text())
    (skills / "folder").symlink_to(tmp_path / "elsewhere")
    agents.mkdir()
    (agents / "out.md").symlink_to(outside)

    assert SkillLibrary(skills).scan() == []
    assert AgentRegistry(agents).scan() == []


def test_a_link_that_stays_in_its_folder_still_loads(tmp_path: Path) -> None:
    write_skill(tmp_path / "kept", "wave", "Wave hello.")
    (tmp_path / "skills").symlink_to(tmp_path / "kept")
    (tmp_path / "kept" / "again").symlink_to(tmp_path / "kept" / "wave")

    assert [s.name for s in SkillLibrary(tmp_path / "skills").scan()] == ["wave"] * 2
