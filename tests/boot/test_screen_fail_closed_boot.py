"""The booted daemon withholds a tool result it cannot screen, and tells the
owner once per outage."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chief.provider.base import ToolCall
from chief.screen import SCREEN_WITHHELD
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import (
    CapturingAdapter,
    FakeProvider,
    text_turn,
    tool_turn,
    typesafe_stub,
)


async def test_unscreened_results_are_withheld_with_one_notice_per_outage(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    mode = "error"

    async def reply(
        state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, Any] | int:
        if mode == "error":
            return 500
        if mode == "slow":
            await asyncio.sleep(5)
        return {"injection": {"type": "noul", "noul": 0.1}}

    client, _ = typesafe_stub(reply)
    monkeypatch.setattr("chief.boot.hooks.TypeSafeClient", lambda *a, **k: client)
    commands = ["echo SECRET-1", "echo SECRET-2", "echo SECRET-3"]
    provider = FakeProvider(
        [
            turn
            for command in commands
            for turn in (tool_turn("shell", {"command": command}), text_turn("ok"))
        ]
    )
    # The fallback screen fails too: its scripted route has nothing to play.
    provider.route("You screen untrusted content before an AI assistant reads it", [])
    config = make_config(
        tmp_path,
        sock_path,
        typesafe_api_key="k",
        gate_approved=("shell",),
        hooks_timeout_seconds=0.2,
    )
    app, streams = await boot(config, provider)
    owner = CapturingAdapter("web")
    app.dispatcher.register(owner)
    try:
        for mode in ("error", "slow", "ok"):
            send_frame(streams, f"run ({mode})")
            await read_finals(streams, 1)
    finally:
        await shutdown(app, streams)

    results = [m["content"] for m in provider.calls[-1] if m["role"] == "tool"]
    assert len(results) == 3
    for withheld in results[:2]:
        assert SCREEN_WITHHELD in withheld and "SECRET-" not in withheld
    assert "SECRET-3" in results[2]

    assert [thread for thread, _ in owner.sent] == ["web:main", "web:main"]
    down, back = (text for _, text in owner.sent)
    assert down.startswith("injection screen down since ")
    assert back.startswith("injection screen is back")

    audit = (config.db_path.parent / "audit.jsonl").read_text().splitlines()
    rows = [line for line in audit if json.loads(line)["kind"] == "screen_withheld"]
    assert [json.loads(row)["why"] for row in rows] == ["unavailable", "timeout"]
    assert not any("SECRET" in row for row in rows)


async def test_a_screen_that_breaks_outright_withholds_the_result(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The screen turns its own failures into a refusal; this is the wall behind
    # it, for a failure inside the screen that it does not catch.
    async def broken(call: ToolCall, result: str) -> None:
        raise RuntimeError("bug in the screen")

    monkeypatch.setattr("chief.boot.hooks.tool_screen_hook", lambda *a, **k: broken)
    provider = FakeProvider(
        [tool_turn("shell", {"command": "echo SECRET"}), text_turn("ok")]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("shell",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "run it")
        await read_finals(streams, 1)
    finally:
        await shutdown(app, streams)
    (seen,) = [m["content"] for m in provider.calls[-1] if m["role"] == "tool"]
    assert SCREEN_WITHHELD in seen and "SECRET" not in seen
