"""The booted daemon holds a shell call that needs network for the owner's card."""

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from chief.config import load_config
from chief.gate_text import pending_text
from chief.tools.shell.frame import resolve_shell
from chief.tools.shell.sandbox import build_sandbox
from tests.boot.test_app import next_reply, web_cockpit, web_send
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.tools.test_shell_sandbox import probe_command, require_sandbox

#: ``shell`` approved; its results unscreened, since the injection screen would
#: eat a scripted model turn.
_CONFIG: dict[str, Any] = {"gate_approved": ("shell",), "typesafe_screen_tools": ()}


def _script(command: str) -> FakeProvider:
    return FakeProvider(
        [
            tool_turn("shell", {"command": command}),
            text_turn("asked"),
            text_turn("done"),
        ]
    )


async def test_a_known_network_command_waits_for_the_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = _script("curl -m 2 http://127.0.0.1:9; touch ran")
    async with web_cockpit(tmp_path, sock_path, provider, **_CONFIG) as (
        _,
        client,
        frames,
    ):
        await web_send(client, "fetch it")
        seen = await next_reply(frames)
        [card] = [f for f in seen if f["type"] == "approval"]
        assert "network access" in card["question"]
        assert provider.calls[1][-1]["content"].endswith(pending_text(1))
        assert not (tmp_path / "ran").exists()

        resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
        assert resp.status_code == 200
        await next_reply(frames)

        assert (tmp_path / "ran").exists()
        assert "[approval #1]" in provider.calls[2][-1]["content"]


async def test_an_offline_network_failure_is_carded_and_rerun_with_network(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    require_sandbox(
        build_sandbox(resolve_shell(), tmp_path / "secrets", (), enabled=True)
    )
    with socket.create_server(("127.0.0.1", 0)) as listener:
        provider = _script(probe_command(tmp_path, listener.getsockname()[1]))
        async with web_cockpit(tmp_path, sock_path, provider, **_CONFIG) as (
            _,
            client,
            frames,
        ):
            await web_send(client, "connect")
            await next_reply(frames)
            assert provider.calls[1][-1]["content"].endswith(pending_text(1))

            resp = await client.post("/approve", json={"id": 1, "answer": "yes"})
            assert resp.status_code == 200
            await next_reply(frames)

    assert "connected" in provider.calls[2][-1]["content"]
    assert "Network is unreachable" not in json.dumps(provider.calls)


async def test_always_on_a_network_card_saves_a_rule_for_the_next_push(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = FakeProvider(
        [
            tool_turn("shell", {"command": "git push nowhere x"}),
            text_turn("asked"),
            text_turn("done"),
            tool_turn("shell", {"command": "git push nowhere y"}),
            text_turn("pushed"),
        ]
    )
    async with web_cockpit(tmp_path, sock_path, provider, **_CONFIG) as (
        app,
        client,
        frames,
    ):
        await web_send(client, "push it")
        seen = await next_reply(frames)
        [card] = [f for f in seen if f["type"] == "approval"]
        assert "always 1 (saves 'shell: git push')" in card["question"]
        resp = await client.post("/approve", json={"id": 1, "answer": "always"})
        assert resp.status_code == 200
        await next_reply(frames)
        saved = load_config(tmp_path / "config.yaml").gate_approved
        assert saved == ("shell: git push",)

        await web_send(client, "again")
        seen = await next_reply(frames)
        assert not [f for f in seen if f["type"] == "approval"]

    audit = (tmp_path / "audit.jsonl").read_text()
    assert '"network:rule"' in audit
