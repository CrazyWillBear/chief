"""The settings panel's routes: each tool's state, always-here rules, auto mode."""

from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.config.schema import ToolProfile
from chief.permissions import Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles
from chief.policy import owner_audience
from tests.web.test_web import WebParts, build_app, login

MCP_TOOL = "mcp_google_list_events"
OWNER = "+15550009999"
STRANGER = "+15559990000"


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


def _rows(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["name"]: row for row in body["tools"]}


def _states(body: dict[str, Any]) -> dict[str, str]:
    return {name: row["state"] for name, row in _rows(body).items()}


async def test_the_panel_requires_sign_in(panel: WebParts) -> None:
    await _signed_in(panel)
    panel[0].cookies.clear()

    assert (await _get(panel)).status_code == 401
    assert await _tool(panel, "off") == 401


async def test_every_tool_is_on_until_the_owner_changes_it(panel: WebParts) -> None:
    await _signed_in(panel)
    body = await _panel(panel)

    assert _states(body) == {"read_file": "on", "shell": "on", MCP_TOOL: "on"}
    assert body["notices"] == []


async def test_tools_are_grouped_by_their_mcp_server(panel: WebParts) -> None:
    await _signed_in(panel)
    rows = _rows(await _panel(panel))

    assert rows[MCP_TOOL]["group"] == "google"
    assert rows["shell"]["group"] == "Built in"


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
    assert _rows(body)["shell"]["holder"] == "owner"

    assert await _tool(panel, "on") == 200
    assert _states(await _panel(panel))["shell"] == "on"
    assert files.tools("web:a") is None


async def test_the_owner_puts_back_a_tool_a_session_took(panel: WebParts) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.set_tools_off("web:a", {"shell": "cli:other"})

    body = await _panel(panel)
    assert _states(body)["shell"] == "off"
    assert _rows(body)["shell"]["holder"] == "cli:other"
    assert await _tool(panel, "on") == 200
    assert files.tools("web:a") is None


async def test_a_tool_no_longer_registered_is_listed_and_can_be_changed(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.set_tools_off("web:a", {"mcp_gone_tool": "owner"})
    files.add_rule("web:a", "ask", "old_tool")

    rows = _rows(await _panel(panel))

    assert rows["mcp_gone_tool"]["state"] == "off"
    assert rows["mcp_gone_tool"]["group"] == "MCP tools"
    assert rows["old_tool"]["state"] == "ask"
    assert await _tool(panel, "on", tool="mcp_gone_tool") == 200
    assert await _tool(panel, "on", tool="old_tool") == 200
    assert files.tools("web:a") is None
    assert files.rules("web:a", "ask") == ()


async def test_a_bad_tool_name_or_state_is_refused(panel: WebParts) -> None:
    await _signed_in(panel)

    assert await _tool(panel, "off", tool="nope") == 404
    assert await _tool(panel, "maybe") == 400


async def test_a_reporting_tool_is_always_on_and_cannot_be_changed(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].files.set_tools_off("web:a", {"send_msg": "owner"})

    body = await _panel(panel)

    assert _states(body)["send_msg"] == "on"
    assert _rows(body)["send_msg"]["fixed"] is True
    assert await _tool(panel, "off", tool="send_msg") == 400
    assert panel[4].files.tools("web:a") == {"off": {"send_msg": "owner"}}


async def test_a_bad_tools_block_shows_every_tool_off_and_cannot_change_them(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("tools: [not, a, block]\n")

    body = await _panel(panel)

    assert _states(body) == {"read_file": "off", "shell": "off", MCP_TOOL: "off"}
    assert any("reporting" in notice for notice in body["notices"])
    assert await _tool(panel, "on") == 409
    assert path.read_text() == "tools: [not, a, block]\n"


async def test_a_chat_with_a_tool_list_shows_the_rest_off_until_the_owner_adds_them(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("tools: {set: texting, on: [read_file]}\n")

    body = await _panel(panel)

    assert _states(body) == {"read_file": "on", "shell": "off", MCP_TOOL: "off"}
    assert _rows(body)["shell"]["editable"] is True
    assert await _tool(panel, "on", tool="shell") == 200
    assert _states(await _panel(panel))["shell"] == "on"


@pytest.mark.parametrize("before", [[], ["on"]], ids=["unlisted", "on"])
async def test_ask_offers_a_tool_the_chats_list_lacks(
    engine: AsyncEngine, tmp_path: Path, before: list[str]
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    for state in [*before, "ask"]:
        body = {"thread": STRANGER, "tool": "shell", "state": state}
        assert (await parts[0].post("/settings/tool", json=body)).status_code == 200

    assert _states((await _get(parts, STRANGER)).json())["shell"] == "ask"


async def test_the_tool_list_select_offers_everything_then_the_named_lists(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    body = await _panel(panel)
    assert body["lists"] == {
        "options": [
            {"value": "", "label": "Everything"},
            *(
                {"value": name, "label": name}
                for name in ("basic", "developer", "file-ops", "texting")
            ),
        ],
        "current": "",
        "several": False,
    }


async def test_a_chat_with_other_people_starts_on_the_texting_list(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    body = (await _get(parts, STRANGER)).json()

    assert body["lists"]["current"] == "texting"
    options = {option["value"]: option for option in body["lists"]["options"]}
    assert list(options) == ["basic", "developer", "file-ops", "full", "texting"]
    assert [name for name in options if "warn" not in options[name]] == ["texting"]
    assert _states(body) == {"read_file": "off", "shell": "off", MCP_TOOL: "off"}
    assert _rows(body)["shell"]["warn"] == [
        "terminal commands, which reach past this chat"
    ]
    assert _rows(body)[MCP_TOOL]["warn"] == [
        "running actions on this machine or in your chats"
    ]

    turned_on = await parts[0].post(
        "/settings/tool", json={"thread": STRANGER, "tool": "shell", "state": "on"}
    )

    assert turned_on.status_code == 200
    assert _states((await _get(parts, STRANGER)).json())["shell"] == "on"


async def test_a_steerable_list_carries_a_warning_only_for_a_chat_with_other_people(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles={"files": ToolProfile(allow=("read_file",))},
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    async def options(thread: str) -> dict[str, dict[str, Any]]:
        body = (await _get(parts, thread)).json()
        return {option["value"]: option for option in body["lists"]["options"]}

    others = await options(STRANGER)
    assert others["files"]["warn"] == ["reading files"]
    assert "warn" not in others["texting"]
    owners = await options("web:a")
    assert "files" in owners
    assert not any("warn" in option for option in owners.values())


async def test_choosing_a_tool_list_writes_the_set_and_refuses_an_unknown_one(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    response = await panel[0].post(
        "/settings/list", json={"thread": "web:a", "list": "texting"}
    )
    assert response.status_code == 200
    assert (await _panel(panel))["lists"]["current"] == "texting"
    refused = await panel[0].post(
        "/settings/list", json={"thread": "web:a", "list": "nosuch"}
    )
    assert refused.status_code == 400


async def test_a_tool_list_the_config_does_not_define_is_named_in_a_notice(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("tools: {set: nosuch}\n")

    body = await _panel(panel)

    assert any("'nosuch' is not defined" in notice for notice in body["notices"])
    assert _states(body) == {"read_file": "off", "shell": "off", MCP_TOOL: "off"}


async def test_a_list_that_is_skipped_is_named_while_the_others_count(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].files.set_tools_list("web:a", ["nosuch", "texting"])

    notices = (await _panel(panel))["notices"]

    assert any(
        "'nosuch' is not defined" in notice and "it is skipped" in notice
        for notice in notices
    )


async def test_a_chat_with_several_lists_shows_them_all_and_keeps_them(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    files = parts[4].files
    files.set_tools_list(STRANGER, ["texting", "file-ops"])

    body = (await _get(parts, STRANGER)).json()
    chosen = await parts[0].post(
        "/settings/list", json={"thread": STRANGER, "list": "texting"}
    )
    switched = await parts[0].post(
        "/settings/tool", json={"thread": STRANGER, "tool": "shell", "state": "on"}
    )

    assert body["lists"]["current"] == "texting and file-ops"
    assert body["lists"]["several"] is True
    # The warning is for what the lists give together.
    assert any("writing files" in n for n in body["notices"])
    assert chosen.status_code == 409
    assert switched.status_code == 200
    assert files.tools(STRANGER) == {"set": ["texting", "file-ops"], "on": ["shell"]}


async def test_a_chat_with_others_already_on_a_wide_group_is_warned(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    async def notices(thread: str, group: str) -> list[str]:
        parts[4].files.set_tools_list(thread, [group])
        body = (await _get(parts, thread)).json()
        return [n for n in body["notices"] if "its people steer" in n]

    [warned] = await notices(STRANGER, "full")
    assert "running actions on this machine or in your chats" in warned
    assert await notices(STRANGER, "texting") == []
    assert await notices("web:a", "full") == []


@pytest.mark.parametrize("tools", ["[not, a, block]", "{set: nosuch}"])
async def test_a_bad_list_in_a_chat_with_other_people_offers_nothing(
    engine: AsyncEngine, tmp_path: Path, tools: str
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    path = session_dir(STRANGER, tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    # An ask rule lists send_msg, which this app does not register.
    path.write_text(f"tools: {tools}\n")
    parts[4].files.add_rule(STRANGER, "ask", "send_msg")

    body = (await _get(parts, STRANGER)).json()

    assert set(_states(body).values()) == {"off"}
    assert any("nothing is offered" in notice for notice in body["notices"])


async def test_send_msg_can_be_switched_off_in_a_chat_with_other_people(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    # An ask rule lists send_msg, which this app does not register.
    parts[4].files.add_rule(STRANGER, "ask", "send_msg")
    row = _rows((await _get(parts, STRANGER)).json())["send_msg"]
    assert (row["state"], row["fixed"], row["note"]) == ("ask", False, None)

    body = {"thread": STRANGER, "tool": "send_msg", "state": "off"}
    assert (await parts[0].post("/settings/tool", json=body)).status_code == 200
    assert _states((await _get(parts, STRANGER)).json())["send_msg"] == "off"


async def test_an_unusable_settings_file_asks_every_call_and_cannot_change(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("ask: 5\n")

    body = await _panel(panel)

    assert _states(body) == {"read_file": "ask", "shell": "ask", MCP_TOOL: "ask"}
    assert body["notices"]
    assert _rows(body)["shell"]["editable"] is False
    assert await _tool(panel, "off") == 409
    assert path.read_text() == "ask: 5\n"


async def test_an_mcp_tool_hidden_in_this_chat_shows_off_with_a_note(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].mcp.registered.add(MCP_TOOL)
    panel[4].mcp.set_hidden("web:a", ("mcp_*",))

    row = _rows(await _panel(panel))[MCP_TOOL]

    assert row["state"] == "off"
    assert row["note"]
    assert row["editable"] is False
    assert await _tool(panel, "on", tool=MCP_TOOL) == 409


async def test_an_opt_in_mcp_tool_not_shown_here_shows_off_with_a_note(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].mcp.opt_in.add(MCP_TOOL)

    row = _rows(await _panel(panel))[MCP_TOOL]

    assert row["state"] == "off"
    assert row["note"]
    assert row["editable"] is False


@pytest.mark.parametrize(
    ("which", "opt_in", "state"),
    [("shown", {MCP_TOOL}, "on"), ("hidden", set(), "off")],
)
async def test_after_a_restart_the_panel_shows_what_the_first_turn_will_be_offered(
    engine: AsyncEngine, tmp_path: Path, which: str, opt_in: set[str], state: str
) -> None:
    await _signed_in(build_app(engine, files=SessionFiles(tmp_path))[1])
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(f"mcp: {{{which}: [mcp_*]}}\n")

    restarted = build_app(engine, files=SessionFiles(tmp_path))[1]
    await login(restarted[0])
    manager = restarted[4]
    manager.mcp.opt_in.update(opt_in)
    manager.mcp.registered.add(MCP_TOOL)

    assert _states(await _panel(restarted))[MCP_TOOL] == state
    assert manager.peek("web:a") is None  # asked before any turn made the session
    await manager.get_or_create("web:a", "web")
    assert _states(await _panel(restarted))[MCP_TOOL] == state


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
    assert path.read_text() == "tools: [not, a, block]\n"


async def test_always_here_rules_are_listed_and_one_can_be_forgotten(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    files.add_rule("web:a", "allow", "shell: git push")
    files.add_rule("web:a", "allow", "read_file")

    assert (await _panel(panel))["always_here"] == ["shell: git push", "read_file"]

    body = {"thread": "web:a", "rule": "shell: git push", "list": "allow"}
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


async def test_an_ask_rule_with_arguments_can_be_forgotten(panel: WebParts) -> None:
    await _signed_in(panel)
    panel[4].files.add_rule("web:a", "ask", 'send_msg(to="bob")')

    async def forget(which: object) -> int:
        body = {"thread": "web:a", "rule": 'send_msg(to="bob")', "list": which}
        return (await panel[0].post("/settings/forget", json=body)).status_code

    assert await forget("nope") == 400
    assert await forget("ask") == 200
    assert (await _panel(panel))["ask_rules"] == []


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


async def test_an_unusable_settings_file_names_its_path_and_locks_auto_mode(
    panel: WebParts, tmp_path: Path
) -> None:
    await _signed_in(panel)
    path = session_dir("web:a", tmp_path) / SETTINGS_FILE
    path.parent.mkdir(parents=True)
    path.write_text("ask: [shell\nauto: yes: no\n")

    body = await _panel(panel)

    assert body["auto_locked"] is True
    assert str(path) in body["notices"][0]


async def test_a_usable_chat_leaves_auto_mode_open(panel: WebParts) -> None:
    await _signed_in(panel)

    assert (await _panel(panel))["auto_locked"] is False


async def _set_chats(parts: WebParts, value: object, thread: str = "web:a") -> int:
    body = {"thread": thread, "chats": value}
    return (await parts[0].post("/settings/permissions", json=body)).status_code


async def test_the_owner_sets_whose_messages_a_chat_may_read(panel: WebParts) -> None:
    await _signed_in(panel)
    assert (await _panel(panel))["permissions"] == {"chats": {"set": None, "all": True}}
    for value, reads_all in (("own", False), ("all", True)):
        assert await _set_chats(panel, value) == 200
        shown = (await _panel(panel))["permissions"]["chats"]
        assert shown == {"set": value, "all": reads_all}
    assert await _set_chats(panel, "") == 200
    assert (await _panel(panel))["permissions"]["chats"]["set"] is None


async def test_a_bad_scope_or_chat_is_refused(panel: WebParts) -> None:
    await _signed_in(panel)
    assert await _set_chats(panel, "everything") == 400
    assert await _set_chats(panel, ["all"]) == 400
    assert await _set_chats(panel, "all", "web:nobody") == 404


async def test_a_bad_permissions_entry_is_named_and_not_overwritten(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    path = panel[4].files.settings_path("web:a")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("permissions: {chats: ALL}\n")
    body = await _panel(panel)
    assert body["permissions"]["chats"]["all"] is False
    assert any("own or all" in notice for notice in body["notices"])
    assert await _set_chats(panel, "all") == 409


async def test_reading_all_chats_warns_in_a_chat_with_other_people(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles={
            "reader": ToolProfile(allow=("reply",), permissions=Permissions("all"))
        },
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    body = (await _get(parts, STRANGER)).json()
    warn = ["reading all your chats"]
    assert body["permissions"]["chats"] == {"set": None, "all": False, "warn": warn}
    options = {o["value"]: o for o in body["lists"]["options"]}
    assert options["reader"]["warn"] == warn
    assert options["reader"]["label"] == "reader (reads all chats)"
    assert options["texting"]["label"] == "texting"


async def test_a_tool_a_changed_full_leaves_out_is_put_on_in_one_chat(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    full = ToolProfile(("*",), ("shell",))
    panel = build_app(engine, files=SessionFiles(tmp_path), profiles={"full": full})[1]
    await _signed_in(panel)
    files = panel[4].files
    body = await _panel(panel)
    assert _states(body)["shell"] == "off"
    assert body["lists"]["options"][0] == {"value": "", "label": "full, without shell"}

    assert await _tool(panel, "on") == 200
    assert _states(await _panel(panel))["shell"] == "on"
    assert files.tools("web:a") == {"on": ["shell"]}
    assert await _tool(panel, "off") == 200
    assert _states(await _panel(panel))["shell"] == "off"
    # One that full has needs no word of its own, so it still follows full.
    assert await _tool(panel, "off", tool="read_file") == 200
    assert await _tool(panel, "on", tool="read_file") == 200
    assert files.tools("web:a") == {"off": {"shell": "owner"}}


async def test_an_opt_in_tool_the_chats_group_names_shows_on(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    group = ToolProfile(("server:google",))
    panel = build_app(engine, files=SessionFiles(tmp_path), profiles={"docs": group})[1]
    await _signed_in(panel)
    panel[4].mcp.opt_in.add(MCP_TOOL)
    assert _rows(await _panel(panel))[MCP_TOOL]["state"] == "off"
    panel[4].files.set_tools_list("web:a", ["docs"])
    assert _rows(await _panel(panel))[MCP_TOOL]["state"] == "on"
