"""The five calls the auto-mode judge wrongly denied on the mini, replayed through
the real daemon: core allows each outright, so the judge is never asked."""

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chief.home import chief_home, code_dir
from tests.boot.test_app import (
    boot,
    make_config,
    read_finals,
    send_frame,
    shutdown,
)
from tests.fakes import FakeProvider, text_turn, tool_turn

_OWNER = "+15551234567"
_REPLAYED: list[tuple[str, dict[str, Any]]] = [
    ("session", {"action": "delete", "thread_key": "web:old"}),
    ("schedule", {"action": "delete", "schedule_id": 1}),
    ("send_msg", {"to": _OWNER, "text": "fwd: your flight"}),
    ("send_msg", {"to": "15551234567", "text": "fwd 2"}),
    ("edit_file", {"path": "data/memory/notes.md", "old": "old", "new": "new"}),
]


async def test_the_five_mini_denials_never_reach_the_judge(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(chief_home())
    Path("config.yaml").write_text("gate:\n  never: []\n")
    notes = Path("data/memory/notes.md")
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text("old")
    classifiers = tmp_path / "cls"
    classifiers.mkdir()
    package = code_dir() / "packages" / "auto-tool-approval"
    shutil.copy(package / "classifiers" / "tool-approval.md", classifiers)
    installed = tmp_path / "installed.yaml"
    installed.write_text("auto-tool-approval:\n  source: bundled\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", installed)
    config = replace(
        make_config(tmp_path, sock_path, imessage_owner_handles=(_OWNER,)),
        classifiers_dir=classifiers,
        models={"default": "test-model", "approval": "approval-model"},
        typesafe_screen_tools=(),  # no screen turns in the script
    )
    # The control: an unasked write outside the instance, which the judge denies.
    outside = tmp_path / "out.txt"
    provider = FakeProvider(
        [
            entry
            for i, (tool, arguments) in enumerate(_REPLAYED)
            for entry in (tool_turn(tool, arguments), text_turn(f"done {i}"))
        ]
        + [
            tool_turn("write_file", {"path": str(outside), "content": "x"}),
            text_turn("DENY"),  # the judge
            text_turn("refused"),
        ]
    )
    app, streams = await boot(config, provider)

    async def say(text: str) -> str:
        send_frame(streams, text)
        return str((await read_finals(streams, 1))[0]["text"])

    try:
        assert "auto" in await say("/auto-mode on")
        for i in range(len(_REPLAYED)):
            assert await say(f"call {i}") == f"done {i}"
        assert await say("write outside") == "refused"
    finally:
        await shutdown(app, streams)

    assert provider.models.count("approval-model") == 1  # only the control
    assert not outside.exists()
    assert notes.read_text() == "new"
    audit = (tmp_path / "audit.jsonl").read_text().splitlines()
    calls = [e for e in map(json.loads, audit) if "tool" in e]
    assert [(e["tool"], e["outcome"]) for e in calls] == [
        *((tool, "core:allow") for tool, _ in _REPLAYED),
        ("write_file", "hook:auto-tool-approval:deny"),
    ]
