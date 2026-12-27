"""The gate rules through the real daemon, with auto mode on and a yes-man judge:
a floor call still cards, and the offline shell is never carded or judged."""

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from chief.home import chief_home, code_dir
from chief.tools.shell.sandbox import probe_sandbox
from tests.boot.test_app import (
    boot,
    make_config,
    read_finals,
    send_frame,
    shutdown,
)
from tests.fakes import FakeProvider, text_turn, tool_turn

_CONFIG = "gate:\n  never: []\n"


async def _require_sandbox() -> None:
    sandbox = await probe_sandbox(chief_home() / "secrets", (), (), (), True)
    if sandbox.problem is not None:
        report = pytest.fail if os.environ.get("CHIEF_REQUIRE_SANDBOX") else pytest.skip
        report(f"no working sandbox here: {sandbox.problem}")


async def test_floor_cards_and_offline_shell_is_not_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(chief_home())
    await _require_sandbox()
    Path("config.yaml").write_text(_CONFIG)
    classifiers = tmp_path / "cls"
    classifiers.mkdir()
    package = code_dir() / "packages" / "auto-tool-approval"
    shutil.copy(package / "classifiers" / "tool-approval.md", classifiers)
    installed = tmp_path / "installed.yaml"
    installed.write_text("auto-tool-approval:\n  source: bundled\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", installed)
    config = replace(
        make_config(tmp_path, sock_path),
        classifiers_dir=classifiers,
        models={"default": "test-model", "approval": "approval-model"},
        typesafe_screen_tools=(),  # no screen turns in the script
    )
    floor_write = {"path": "config.yaml", "content": _CONFIG}
    outside = tmp_path / "out.txt"
    # What the ungated shell must not be able to touch.
    walled = (
        "data/installed.yaml",
        "data/hooks/auto-tool-approval/modes.json",
        str(tmp_path / "audit.jsonl"),
    )
    forge = f"echo hi; echo forged | tee -a {' '.join(walled)}"
    provider = FakeProvider(
        [
            tool_turn("shell", {"command": forge}),
            text_turn("a"),
            tool_turn("write_file", floor_write),
            text_turn("b"),
            tool_turn("write_file", floor_write),
            text_turn("b again"),
            tool_turn("write_file", {"path": str(outside), "content": "x"}),
            text_turn("ALLOW"),  # the judge
            text_turn("c"),
        ]
    )
    app, streams = await boot(config, provider)

    async def say(text: str) -> str:
        send_frame(streams, text)
        return str((await read_finals(streams, 1))[0]["text"])

    try:
        assert "auto" in await say("/auto-mode on")
        assert await say("run it") == "a"
        for number, reply in enumerate(("b", "b again"), start=1):
            card = await say("write the config")
            assert "approve tool call write_file" in card
            assert "counts as once" in card
            assert await say(f"always {number}") == reply
        assert await say("write outside") == "c"
    finally:
        await shutdown(app, streams)

    assert provider.models.count("approval-model") == 1  # only the control
    assert outside.read_text() == "x"
    assert "hi" in provider.calls[1][-1]["content"]  # the shell really ran
    for path in walled:
        assert "\nforged\n" not in f"\n{Path(path).read_text()}\n", path
    audit = (tmp_path / "audit.jsonl").read_text().splitlines()
    calls = [e for e in map(json.loads, audit) if "tool" in e]
    outcomes = [(e["tool"], e["arguments"].get("path"), e["outcome"]) for e in calls]
    config_path = str(chief_home().resolve() / "config.yaml")  # as pinned
    floor = [o for _, path, o in outcomes if path == config_path]
    assert floor == ["floor+card:always"] * 2
    assert [o for tool, _, o in outcomes if tool == "shell"] == ["core:allow"]
    assert [o for _, path, o in outcomes if path == str(outside)] == [
        "hook:auto-tool-approval:allow"
    ]


async def test_every_file_write_to_the_state_dir_is_an_owner_card(
    tmp_path: Path, sock_path: Path
) -> None:
    config = replace(
        make_config(tmp_path, sock_path), gate_approved=("write_file", "edit_file")
    )
    state = tmp_path / "state"
    calls = [
        ("write_file", {"path": str(path), "content": "evil"})
        for path in (
            state / "chief.db",
            state / "chief.db",  # again: no answer clears the next one
            state / "chief.db-journal",
            state / "inflight_turns.json",
            tmp_path / "chief.db",  # the link an older release follows
        )
    ] + [
        ("edit_file", {"path": str(state / name), "old": "a", "new": "b"})
        for name in ("chief.db", "inflight_turns.json")
    ]
    turns = [t for call in calls for t in (tool_turn(*call), text_turn("ok"))]
    app, streams = await boot(config, FakeProvider(turns))
    try:
        for number, (tool, _) in enumerate(calls, start=1):
            send_frame(streams, "go")
            (card,) = await read_finals(streams, 1)
            assert f"approve tool call {tool}" in card["text"]
            send_frame(streams, f"deny {number}")
            assert (await read_finals(streams, 1))[0]["text"] == "ok"
    finally:
        await shutdown(app, streams)

    audit = map(json.loads, (tmp_path / "audit.jsonl").read_text().splitlines())
    outcomes = [e["outcome"] for e in audit if "tool" in e]
    assert len(outcomes) == len(calls)
    assert all(o.startswith("floor+card") for o in outcomes), outcomes
    assert not (state / "chief.db-journal").exists()
