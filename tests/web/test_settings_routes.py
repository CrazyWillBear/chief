"""The settings panel's routes: each tool's state, always-here rules, auto mode."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.session_files import SETTINGS_FILE, SessionFiles, session_dir
from tests.web.test_web import WebParts, build_app, login


@pytest.fixture
def panel(engine: AsyncEngine, tmp_path: Path) -> WebParts:
    return build_app(engine, files=SessionFiles(tmp_path))[1]


async def _signed_in(panel: WebParts) -> None:
    client, _, _, store, _, _, _ = panel
    await login(client)
    await store.ensure_session("web:a", "web")


async def _get(panel: WebParts, thread: str = "web:a") -> httpx.Response:
    return await panel[0].get("/settings", params={"thread": thread})


async def _panel(panel: WebParts) -> dict[str, Any]:
    body: dict[str, Any] = (await _get(panel)).json()
    return body


async def _tool(panel: WebParts, state: str, tool: str = "shell") -> int:
    body = {"thread": "web:a", "tool": tool, "state": state}
    return (await panel[0].post("/settings/tool", json=body)).status_code


def _states(body: dict[str, Any]) -> dict[str, str]:
    return {row["name"]: row["state"] for row in body["tools"]}


async def test_the_panel_requires_sign_in(panel: WebParts) -> None:
    await _signed_in(panel)
    panel[0].cookies.clear()

    assert (await _get(panel)).status_code == 401
    assert await _tool(panel, "off") == 401


async def test_every_tool_is_on_until_the_owner_changes_it(panel: WebParts) -> None:
    await _signed_in(panel)

    assert _states(await _panel(panel)) == {"read_file": "on", "shell": "on"}


async def test_an_unknown_chat_is_refused(panel: WebParts) -> None:
    await _signed_in(panel)

    assert (await _get(panel, "web:x")).status_code == 404
    body = {"thread": "web:x", "tool": "shell", "state": "off"}
    assert (await panel[0].post("/settings/tool", json=body)).status_code == 404


async def test_ask_then_off_then_on_writes_the_chat_file(panel: WebParts) -> None:
    await _signed_in(panel)
    files = panel[4].files

    assert await _tool(panel, "ask") == 200
    assert _states(await _panel(panel))["shell"] == "ask"
    assert files.rules("web:a", "ask") == ("shell",)

    assert await _tool(panel, "off") == 200
    body = await _panel(panel)
    assert _states(body)["shell"] == "off"
    assert files.rules("web:a", "ask") == ()
    assert files.tools("web:a") == {"off": {"shell": "owner"}}
    holders = {row["name"]: row["holder"] for row in body["tools"]}
    assert holders["shell"] == "owner"

    assert await _tool(panel, "on") == 200
    assert _states(await _panel(panel))["shell"] == "on"
    assert files.tools("web:a") is None


async def test_the_owner_puts_back_a_tool_a_session_took(panel: WebParts) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.set_tools_off("web:a", {"shell": "cli:other"})

    assert _states(await _panel(panel))["shell"] == "off"
    assert await _tool(panel, "on") == 200
    assert files.tools("web:a") is None


async def test_a_bad_tool_name_or_state_is_refused(panel: WebParts) -> None:
    await _signed_in(panel)

    assert await _tool(panel, "off", tool="nope") == 404
    assert await _tool(panel, "maybe") == 400


async def test_a_bad_tools_block_shows_the_tools_the_agent_cannot_use_as_off(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("tools: [not, a, block]\n")

    assert _states(await _panel(panel)) == {"read_file": "off", "shell": "off"}


async def test_a_change_counts_as_the_owner_typing_in_the_chat(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    manager = panel[4]
    await manager.set_made_by("web:a", "agent:x")
    assert await manager.made_unasked("web:a", "agent:x")

    assert await _tool(panel, "ask") == 200

    assert not await manager.made_unasked("web:a", "agent:x")


async def test_a_chat_whose_tools_block_is_bad_is_not_changed(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("tools: [not, a, block]\n")

    response = await panel[0].post(
        "/settings/tool", json={"thread": "web:a", "tool": "shell", "state": "off"}
    )

    assert response.status_code == 409
    assert "not saved" in response.text
    assert path.read_text() == "tools: [not, a, block]\n"


async def test_always_here_rules_are_listed_and_one_can_be_removed(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.add_rule("web:a", "allow", "shell: git push")
    files.add_rule("web:a", "allow", "read_file")

    assert (await _panel(panel))["always_here"] == ["shell: git push", "read_file"]

    body = {"thread": "web:a", "rule": "shell: git push"}
    assert (await panel[0].post("/settings/forget", json=body)).status_code == 200
    assert (await _panel(panel))["always_here"] == ["read_file"]


async def test_ask_rules_with_arguments_are_listed_apart_from_tool_states(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.add_rule("web:a", "ask", "shell")
    files.add_rule("web:a", "ask", 'send_msg(to="bob")')

    body = await _panel(panel)

    assert _states(body)["shell"] == "ask"
    assert body["ask_rules"] == ['send_msg(to="bob")']


async def test_auto_mode_is_set_per_chat_or_back_to_the_default(
    panel: WebParts,
) -> None:
    await _signed_in(panel)

    async def set_auto(value: object) -> int:
        body = {"thread": "web:a", "auto": value}
        return (await panel[0].post("/settings/auto", json=body)).status_code

    assert (await _panel(panel))["auto"] is None
    assert await set_auto(True) == 200
    assert (await _panel(panel))["auto"] is True
    assert await set_auto(None) == 200
    assert (await _panel(panel))["auto"] is None
    assert await set_auto("yes") == 400
