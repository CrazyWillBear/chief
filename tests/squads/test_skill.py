"""The squads skill names only what exists: tools, actions, flags and commands.

Each single-backtick span in the skill is checked against the live tool specs
and the replies of ``/help``, ``/squad`` and ``/session``, so a renamed action
fails here instead of leaving an agent to guess. Prose may not name a tool, a
command or a parameter outside backticks, so no name escapes the check.
"""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from chief.home import code_dir
from chief.provider.base import ToolSpec
from chief.skills import SkillLibrary
from tests.boot.test_app import (
    Streams,
    boot,
    make_config,
    read_finals,
    send_frame,
    shutdown,
)
from tests.fakes import FakeProvider, text_turn
from tests.squads.test_service import store_groups

SPAN = re.compile(r"`([^`\n]+)`")
#: Single-word names a span may hold that are neither a tool, a command nor a property.
NAMED = {
    "messaging",
    "@name",
    "@everyone",
    "<squad>",
    "squad/<squad>/<name>",
    "squads/<folder>/Instructions.md",
    "auto-tool-approval",
}
#: Names that must not appear in prose: a command, or a tool or parameter name.
UNCHECKED = (
    re.compile(r"(?<![\w<|/.-])/[a-z]"),
    re.compile(r"\b[a-z]+_[a-z_]+\b"),
)
#: The commands whose verbs and flags the skill names.
VERBED = ("squad", "session")


@dataclass(frozen=True)
class Surface:
    """What the skill may name: the live specs and the command replies."""

    specs: dict[str, ToolSpec]
    commands: set[str]
    usage: dict[str, dict[str, str]]  # command -> verb -> its usage line

    def properties(self) -> set[str]:
        return {
            key
            for spec in self.specs.values()
            for key in spec.parameters.get("properties", {})
        }

    def problem(self, span: str) -> str | None:
        """Say why a backticked span names something that doesn't exist, or None."""
        head, *rest = span.split()
        if head.startswith("/"):
            return self._command_problem(head[1:], rest)
        if head in self.specs:
            return self._tool_problem(head, rest)
        if rest or head not in self.properties() | NAMED:
            return f"{span!r} is not a tool, command, parameter or known name"
        return None

    def _command_problem(self, name: str, rest: list[str]) -> str | None:
        if name not in self.commands:
            return f"/{name} is not a command"
        if name not in VERBED or not rest:
            return None
        verb, *_ = rest
        line = self.usage[name].get(verb)
        if line is None:
            return f"{verb!r} is not a /{name} verb"
        flags = re.findall(r"--[\w-]+", " ".join(rest))
        missing = [flag for flag in flags if flag not in line]
        return f"/{name} {verb} has no {missing}" if missing else None

    def _tool_problem(self, name: str, rest: list[str]) -> str | None:
        properties = self.specs[name].parameters.get("properties", {})
        for word in rest:
            key, equals, value = word.partition("=")
            if not equals or key not in properties:
                return f"{word!r} is not a parameter of {name}"
            allowed = properties[key].get("enum")
            if allowed is not None and value not in allowed:
                return f"{value!r} is not a {key} of {name}"
        return None


async def _reply(streams: Streams, text: str) -> str:
    send_frame(streams, text)
    (final,) = await read_finals(streams, 1)
    return str(final["text"])


def _usage(reply: str, command: str) -> dict[str, str]:
    """The verb usage lines of a ``usage: one of`` reply, by verb."""
    lines = [line for line in reply.splitlines() if line.startswith(f"/{command} ")]
    return {line.split()[1]: line for line in lines}


async def _offered_finish(provider: FakeProvider) -> None:
    """Wait until a temporary member has been offered ``finish``."""

    async def poll() -> None:
        while not any(
            spec.name == "finish" for offered in provider.tool_specs for spec in offered
        ):
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout=10)


def _skill_body() -> str:
    skill = SkillLibrary(code_dir() / "core-skills").get("squads")
    assert skill is not None, "core-skills/squads/SKILL.md is missing"
    return skill.body()


async def test_the_skill_names_only_what_exists(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("ok") for _ in range(30)])
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        help_reply = await _reply(streams, "/help")
        squad_reply = await _reply(streams, "/squad")
        session_reply = await _reply(streams, "/session")
        await _reply(streams, "/squad new site --leader lead")
        await store_groups(app.engine, "site", ["full"])  # so every tool is offered
        await _reply(streams, "/squad add site helper --temporary --message go")
        await _offered_finish(provider)
    finally:
        await shutdown(app, streams)

    assert help_reply.startswith("commands: ")
    surface = Surface(
        specs={spec.name: spec for offered in provider.tool_specs for spec in offered},
        commands={
            name.removeprefix("/")
            for name in help_reply.removeprefix("commands: ").split(", ")
        },
        usage={
            "squad": _usage(squad_reply, "squad"),
            "session": _usage(session_reply, "session"),
        },
    )
    body = _skill_body()

    assert "```" not in body
    problems = [
        f"`{span}`: {problem}"
        for span in SPAN.findall(body)
        if (problem := surface.problem(span))
    ]
    assert problems == []
    prose = SPAN.sub(" ", body)
    assert [p.pattern for p in UNCHECKED if p.search(prose)] == []
    # The checker itself rejects what the skill must never name.
    assert surface.problem("squad action=promote")
    assert surface.problem("/squad promote")
    assert surface.problem("squad_vote")


def test_no_shipped_doc_describes_the_charter_workflow() -> None:
    assert not (code_dir() / "core-skills/swarm").exists()
    roots = ("core-skills", "core-agents", "packages", "prompts", "docs")
    docs = [path for root in roots for path in (code_dir() / root).rglob("*.md")]
    docs += [code_dir() / name for name in ("README.md", "DESIGN.md", "CLAUDE.md")]
    charter = re.compile(r"charter|data/swarms", re.IGNORECASE)
    offenders = [
        path.relative_to(code_dir()).as_posix()
        for path in docs
        if charter.search(path.read_text())
    ]
    assert offenders == []


def test_the_skill_teaches_when_each_kind_fits() -> None:
    body = _skill_body()
    for word in ("Subagent", "Temporary session", "Member"):
        assert word in body
    assert "squad member" in " ".join(body.split())


def test_a_progress_note_does_not_stand_in_for_the_result() -> None:
    body = " ".join(_skill_body().split())
    assert "carries its result" not in body
    assert "progress note" in body
    assert "sends its result with `send_msg`" in body


def test_every_task_update_example_names_its_task() -> None:
    updates = [
        span
        for span in SPAN.findall(_skill_body())
        if span.startswith("squad_task action=update")
    ]
    assert updates
    assert [span for span in updates if "number=<N>" not in span] == []
