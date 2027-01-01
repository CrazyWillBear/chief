"""The settings panel's routes: each tool's state, always-here rules, auto mode."""

import asyncio
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.config.schema import ToolProfile
from chief.permissions import Internet, Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles
from chief.policy import owner_audience
from tests.web import test_web
from tests.web.test_web import WebParts, build_app, login

MCP_TOOL = "mcp_google_list_events"
OWNER = "+15550009999"
STRANGER = "+15559990000"


@pytest.fixture
async def others(engine: AsyncEngine, tmp_path: Path) -> WebParts:
    """The panel signed in, with a chat that has other people in it."""
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles={
            "files": ToolProfile(allow=("read_file",)),
            "reader": ToolProfile(allow=("reply",), permissions=Permissions("all")),
            "online": ToolProfile(permissions=Permissions(internet="yes")),
        },
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    return parts


@pytest.fixture
def panel(engine: AsyncEngine, tmp_path: Path) -> WebParts:
    return build_app(engine, files=SessionFiles(tmp_path))[1]


async def _signed_in(panel: WebParts) -> None:
    client, _, _, store, _, _, _ = panel
    await login(client)
    await store.ensure_session("web:a", "web")


async def _change(
    panel: WebParts, what: str, thread: str = "web:a", **body: object
) -> httpx.Response:
    return await panel[0].post(f"/settings/{what}", json={"thread": thread, **body})


async def _agreeing(panel: WebParts, what: str, **body: object) -> str:
    """Change the stranger's chat, saying yes to a question; the last answer's text."""
    answer = await _change(panel, what, STRANGER, **body)
    if answer.text:
        answer = await _change(panel, what, STRANGER, agreed=answer.text, **body)
    assert answer.status_code == 200, answer.text
    return answer.text


async def _get(panel: WebParts, thread: str = "web:a") -> httpx.Response:
    return await panel[0].get("/settings", params={"thread": thread})


async def _panel(panel: WebParts) -> dict[str, Any]:
    body: dict[str, Any] = (await _get(panel)).json()
    return body


async def _tool(panel: WebParts, state: str, tool: str = "shell") -> int:
    body = {"thread": "web:a", "tools": {tool: state}}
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
    body = {"thread": "web:x", "tools": {"shell": "off"}}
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
    assert await _tool(panel, "off", tool="send_msg") == 409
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
    others: WebParts, before: list[str]
) -> None:
    for state in [*before, "ask"]:
        assert await _agreeing(others, "tool", tools={"shell": state}) == ""

    row = _rows((await _get(others, STRANGER)).json())["shell"]
    assert (row["state"], row["changed"], row["groups"]) == ("ask", True, [])


async def test_a_chat_with_other_people_starts_on_texting(others: WebParts) -> None:
    body = (await _get(others, STRANGER)).json()

    assert body["other_people"] is True
    assert body["groups"] == [{"name": "texting", "missing": False}]
    assert body["steer"] == []
    assert _states(body) == {"read_file": "off", "shell": "off", MCP_TOOL: "off"}


async def test_a_group_that_no_longer_exists_is_marked_and_gives_nothing(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].files.set_tools_list("web:a", ["nosuch", "texting"])

    body = await _panel(panel)

    assert body["groups"] == [
        {"name": "nosuch", "missing": True},
        {"name": "texting", "missing": False},
    ]
    assert set(_states(body).values()) == {"off"}


async def test_a_chat_with_others_already_on_a_wide_group_is_warned(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    audience = partial(owner_audience, owner_handles=(OWNER,))
    parts = build_app(engine, files=SessionFiles(tmp_path), audience=audience)[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    async def steer(thread: str, group: str) -> list[dict[str, Any]]:
        parts[4].files.set_tools_list(thread, [group])
        body = (await _get(parts, thread)).json()
        # The panel says it in its steer box alone, not in a notice too.
        assert not [n for n in body["notices"] if "steer" in n]
        return body["steer"]  # type: ignore[no-any-return]

    [warned] = await steer(STRANGER, "full")
    assert warned["group"] == "full"
    assert "running actions on this machine or in your chats" in warned["words"]
    assert await steer(STRANGER, "texting") == []
    assert await steer("web:a", "full") == []


@pytest.mark.parametrize("tools", ["[not, a, block]", "{set: nosuch}"])
async def test_a_bad_list_in_a_chat_with_other_people_offers_nothing(
    others: WebParts, tools: str
) -> None:
    path = others[4].files.settings_path(STRANGER)
    path.parent.mkdir(parents=True)
    path.write_text(f"tools: {tools}\n")
    # An ask rule lists send_msg, which this app does not register.
    others[4].files.add_rule(STRANGER, "ask", "send_msg")

    body = (await _get(others, STRANGER)).json()

    assert set(_states(body).values()) == {"off"}


async def test_send_msg_asks_in_a_chat_with_other_people_until_set_to_on(
    others: WebParts,
) -> None:
    files = others[4].files

    async def row() -> dict[str, Any]:
        return _rows((await _get(others, STRANGER)).json())["send_msg"]

    # An ask rule for it lists send_msg, which this app does not register.
    files.add_rule(STRANGER, "ask", "send_msg")
    shown = await row()
    assert (shown["state"], shown["fixed"], shown["changed"]) == ("ask", False, True)
    assert "your own chats" in shown["note"]

    assert await _agreeing(others, "tool", tools={"send_msg": "off"}) == ""
    assert (await row())["state"] == "off"
    files.add_rule(STRANGER, "ask", "send_msg")  # listed again
    assert await _agreeing(others, "tool", tools={"send_msg": "on"}) == ""
    assert files.tools(STRANGER) == {"unasked": ["send_msg"]}
    # Ask, Off and Undo each take that back.
    for state in ("ask", "off", "default"):
        files.add_rule(STRANGER, "ask", "send_msg")
        await _agreeing(others, "tool", tools={"send_msg": "on"})
        await _agreeing(others, "tool", tools={"send_msg": state})
        assert "unasked" not in (files.tools(STRANGER) or {})


async def test_messaging_the_owners_chats_unasked_waits_for_a_yes(
    others: WebParts,
) -> None:
    files = others[4].files
    files.set_tools(STRANGER, {"send_msg": ["on"]})  # as before there was a clearance
    files.add_rule(
        STRANGER, "ask", "send_msg"
    )  # lists it, as this app has no such tool
    asked = await _change(others, "tool", STRANGER, tools={"send_msg": "on"})
    assert "messaging your own chats without asking" in asked.text
    assert files.tools(STRANGER) == {"on": ["send_msg"]}
    await _agreeing(others, "tool", tools={"send_msg": "on"})
    body = (await _get(others, STRANGER)).json()
    assert _states(body)["send_msg"] == "on"
    assert body["steer"] == [
        {"tool": "send_msg", "words": ["messaging your own chats without asking"]}
    ]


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


async def test_an_opt_in_tool_is_off_until_it_is_put_on_in_one_chat(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    panel = build_app(engine, files=SessionFiles(tmp_path), opt_in=("google",))[1]
    await _signed_in(panel)
    row = _rows(await _panel(panel))[MCP_TOOL]
    assert (row["state"], row["groups"], row["editable"]) == ("off", [], True)
    assert "Off unless a group names its service" in row["note"]

    assert await _tool(panel, "on", tool=MCP_TOOL) == 200
    assert panel[4].files.tools("web:a") == {"on": [MCP_TOOL]}
    row = _rows(await _panel(panel))[MCP_TOOL]
    assert (row["state"], row["changed"], row["note"]) == ("on", True, None)
    assert await _tool(panel, "default", tool=MCP_TOOL) == 200
    assert panel[4].files.tools("web:a") is None


async def test_several_tools_change_in_one_write_or_none_does(
    panel: WebParts, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    writes: list[object] = []
    store = files._store_many

    def counting(thread_key: str, changes: Any) -> None:
        writes.append(changes)
        store(thread_key, changes)

    monkeypatch.setattr(files, "_store_many", counting)
    picks = {"shell": "ask", "read_file": "off"}
    assert (await _change(panel, "tool", tools=picks)).status_code == 200
    assert len(writes) == 1
    states = _states(await _panel(panel))
    assert (states["shell"], states["read_file"]) == ("ask", "off")

    for bad, status in ({"nope": "on"}, 404), ({"send_msg": "off"}, 404):
        answer = await _change(panel, "tool", tools={"shell": "off", **bad})
        assert answer.status_code == status
    malformed: list[dict[str, Any]] = [
        {},
        {"tools": {}},
        {"tools": ["shell"]},
        {"tools": {"shell": 1}},
    ]
    for body in malformed:
        assert (await _change(panel, "tool", **body)).status_code == 400
    assert _states(await _panel(panel)) == states

    undone = {"shell": "default", "read_file": "default"}
    assert (await _change(panel, "tool", tools=undone)).status_code == 200
    assert files.tools("web:a") is None and files.rules("web:a", "ask") == ()


async def test_one_question_covers_every_tool_of_a_write(others: WebParts) -> None:
    picks = {"shell": "on", "read_file": "ask", MCP_TOOL: "off"}
    asked = (await _change(others, "tool", STRANGER, tools=picks)).text
    assert "terminal commands" in asked and "reading files" in asked
    assert "shell set to On" in asked and "read_file set to Ask" in asked
    assert MCP_TOOL not in asked  # it is off already
    assert others[4].files.tools(STRANGER) is None
    assert await _agreeing(others, "tool", tools=picks) == ""
    states = _states((await _get(others, STRANGER)).json())
    assert (states["shell"], states["read_file"]) == ("on", "ask")


async def test_a_whole_service_goes_off_and_comes_back(panel: WebParts) -> None:
    await _signed_in(panel)
    files, google = panel[4].files, "server:google"
    files.set_tools("web:a", {MCP_TOOL: ["ask"], "mcp_google_later": ["on"]})
    assert await _tool(panel, "off", tool=google) == 200
    # Nothing of the service's own is left to get past it, there now or not.
    assert files.tools("web:a") == {"off": {google: "owner"}}
    assert files.rules("web:a", "ask") == ()
    body = await _panel(panel)
    assert body["services_off"] == {"google": "owner"}
    row = _rows(body)[MCP_TOOL]
    assert (row["state"], row["changed"], row["holder"]) == ("off", True, "owner")
    assert google not in _rows(body)

    # One tool gets past it by its own name, and off again.
    assert await _tool(panel, "on", tool=MCP_TOOL) == 200
    assert files.tools("web:a") == {"on": [MCP_TOOL], "off": {google: "owner"}}
    assert _rows(await _panel(panel))[MCP_TOOL]["state"] == "on"
    assert await _tool(panel, "off", tool=MCP_TOOL) == 200
    assert files.tools("web:a") == {"off": {google: "owner"}}

    for state, own in (("on", None), ("ask", None), ("default", None)):
        assert await _tool(panel, "off", tool=google) == 200
        assert await _tool(panel, state, tool=google) == 200
        assert files.tools("web:a") == own
        want = "on" if state == "default" else state
        assert _states(await _panel(panel))[MCP_TOOL] == want
    assert await _tool(panel, "off", tool="server:nosuch") == 404


async def test_switching_a_service_off_leaves_one_named_like_it_alone(
    engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = "mcp_google_docs_read"
    names = [*test_web._tool_names(), docs]
    monkeypatch.setattr(test_web, "_tool_names", lambda: names)
    servers = {MCP_TOOL: "google", docs: "google_docs"}
    monkeypatch.setattr(test_web, "_tool_servers", lambda: servers)
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles={"both": ToolProfile(("server:google", "server:google_docs"))},
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    files, google = parts[4].files, {"server:google": "off"}
    files.set_tools_list(STRANGER, ["both"])
    files.set_tools(STRANGER, {docs: ["on", "ask"]})

    answer = await _change(parts, "tool", STRANGER, tools=google)

    assert (answer.status_code, answer.text) == (200, "")
    assert _states((await _get(parts, STRANGER)).json())[docs] == "ask"

    # One of no server there now goes to the longest name it could be of, and its
    # question outlasts a switch that only takes away.
    del servers[docs]
    later = "mcp_google_later"
    files.set_tools(STRANGER, {"server:google_docs": ["off"], later: ["on", "ask"]})
    assert (await _change(parts, "tool", STRANGER, tools=google)).status_code == 200
    assert (files.tools(STRANGER) or {})["on"] == [docs]
    assert files.rules(STRANGER, "ask") == (docs, later)


async def test_a_service_that_is_not_there_now_comes_back_only_after_a_yes(
    others: WebParts,
) -> None:
    files = others[4].files
    files.set_tools(STRANGER, {"server:mail": ["off"]})
    asked = await _change(others, "tool", STRANGER, tools={"server:mail": "default"})
    assert "running actions" in asked.text and "server:mail" in asked.text
    assert await _agreeing(others, "tool", tools={"server:mail": "default"}) == ""
    assert files.tools(STRANGER) is None


async def test_a_tool_a_package_gives_can_be_switched_off(
    others: WebParts, monkeypatch: pytest.MonkeyPatch
) -> None:
    sets = others[4].tool_sets
    monkeypatch.setattr(sets, "_chat_tools", lambda _thread: {MCP_TOOL})
    row = _rows((await _get(others, STRANGER)).json())[MCP_TOOL]
    assert (row["state"], row["base"], row["changed"]) == ("on", "on", False)
    assert row["packaged"]

    off = await _change(others, "tool", STRANGER, tools={MCP_TOOL: "off"})

    assert (off.status_code, off.text) == (200, "")
    assert not sets.admits(STRANGER, MCP_TOOL, other_people=True)


async def test_adding_a_group_back_names_the_tools_a_package_gives_again(
    others: WebParts, monkeypatch: pytest.MonkeyPatch
) -> None:
    sets, files = others[4].tool_sets, others[4].files
    monkeypatch.setattr(sets, "_chat_tools", lambda _thread: {MCP_TOOL})
    # A chat that has a group has the package's tool already.
    files.set_tools_list(STRANGER, ["texting"])
    more = await _change(others, "groups", STRANGER, add="files")
    assert "read_file" in more.text and MCP_TOOL not in more.text
    files.set_tools_list(STRANGER, [])

    asked = await _change(others, "groups", STRANGER, add="texting")

    assert asked.text.startswith("Other people in "), asked.text
    assert MCP_TOOL in asked.text
    assert files.tools(STRANGER) == {"set": []}
    assert await _agreeing(others, "groups", add="texting") == ""
    assert sets.admits(STRANGER, MCP_TOOL, other_people=True)


@pytest.mark.parametrize(
    ("allow", "later"),
    [("server:google", True), ("mcp_google_*", True), (MCP_TOOL, False)],
)
async def test_the_question_says_a_services_later_tools_come_on_through_the_group(
    others: WebParts, allow: str, later: bool
) -> None:
    others[4].tool_sets.set_profiles({"cal": ToolProfile((allow,))})
    files = others[4].files
    files.set_tools_list(STRANGER, ["cal"])
    files.set_tools(STRANGER, {"server:google": ["off"]})

    picks = {"server:google": "ask"}
    asked = await _change(others, "tool", STRANGER, tools=picks)

    said = "Tools google gets later come On through cal."
    assert (said in asked.text) is later, asked.text
    assert await _agreeing(others, "tool", tools=picks) == ""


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
        "/settings/tool", json={"thread": "web:a", "tools": {"shell": "off"}}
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

    assert body["locked"] is True
    assert str(path) in body["notices"][0]


async def test_a_usable_chat_leaves_auto_mode_open(panel: WebParts) -> None:
    await _signed_in(panel)

    assert (await _panel(panel))["locked"] is False


async def _set_chats(parts: WebParts, value: object, thread: str = "web:a") -> int:
    body = {"thread": thread, "chats": value}
    return (await parts[0].post("/settings/permissions", json=body)).status_code


async def test_the_owner_sets_whose_messages_a_chat_may_read(panel: WebParts) -> None:
    await _signed_in(panel)
    assert (await _panel(panel))["permissions"] == {
        "chats": {"set": None, "now": "all", "from": ["full"]},
        "internet": {"set": None, "now": "ask", "from": []},
        "files": {"set": None, "now": "any", "from": []},
    }
    # What the groups give already is not a choice of the chat's own.
    for value, own in (("own", "own"), ("all", None), ("own", "own"), ("", None)):
        assert await _set_chats(panel, value) == 200
        shown = (await _panel(panel))["permissions"]["chats"]
        assert shown == {"set": own, "now": own or "all", "from": ["full"]}


async def test_the_owner_sets_a_chats_internet_and_keeps_what_it_reads(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    files = panel[4].files
    assert await _set_chats(panel, "own") == 200
    settings: list[tuple[str, Internet | None]] = [("no", "no"), ("ask", None)]
    for value, own in settings:
        assert (await _change(panel, "permissions", internet=value)).text == ""
        assert files.permissions("web:a") == Permissions("own", own)
        shown = (await _panel(panel))["permissions"]["internet"]
        assert shown == {"set": own, "now": value, "from": []}


async def test_going_online_without_asking_waits_for_a_yes_in_any_chat(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    panel[4].tool_sets.set_profiles(
        {"online": ToolProfile(permissions=Permissions(internet="yes"))}
    )
    files = panel[4].files
    for what, body in (
        ("permissions", {"internet": "yes"}),
        ("groups", {"add": "online"}),
    ):
        asked = (await _change(panel, what, **body)).text
        assert "sent out without asking you" in asked and "web:a" in asked
        assert files.permissions("web:a").internet is None
        assert files.tools("web:a") is None
        assert (await _change(panel, what, **body, agreed=asked)).text == ""
        now = (await _panel(panel))["permissions"]["internet"]["now"]
        assert now == "yes"
        await _change(panel, "permissions", internet="")


async def test_without_a_sandbox_the_internet_cant_be_set(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    panel = build_app(engine, files=SessionFiles(tmp_path), walled=False)[1]
    await _signed_in(panel)
    shown = (await _panel(panel))["permissions"]
    assert "without walls" in shown["internet"]["unset"]
    assert "unset" not in shown["chats"]
    refused = await _change(panel, "permissions", internet="no")
    assert refused.status_code == 409
    assert panel[4].files.permissions("web:a").internet is None


async def test_reaching_any_file_waits_for_a_yes_where_there_are_other_people(
    others: WebParts,
) -> None:
    files = others[4].files
    body = (await _get(others, STRANGER)).json()
    assert body["permissions"]["files"] == {"set": None, "now": "own", "from": []}
    asked = await _change(others, "permissions", STRANGER, files="any")
    assert "reading every file chief can" in asked.text
    assert files.permissions(STRANGER).files is None
    assert await _agreeing(others, "permissions", files="any") == ""
    assert files.permissions(STRANGER).files == "any"


async def test_a_permissions_change_names_one_known_permission(panel: WebParts) -> None:
    await _signed_in(panel)
    for body in ({}, {"internet": "maybe"}, {"chats": "own", "internet": "no"}):
        assert (await _change(panel, "permissions", **body)).status_code == 400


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
    assert body["permissions"]["chats"]["now"] == "own"
    assert any("own or all" in notice for notice in body["notices"])
    assert await _set_chats(panel, "all") == 409


CHANGES: dict[str, dict[str, Any]] = {
    "name": {"name": "Trip"},
    "groups": {"add": "basic"},
    "tool": {"tools": {"shell": "off"}},
    "permissions": {"chats": "own"},
    "instructions": {"text": "Be brief.", "before": ""},
    "model": {"model": "fast"},
    "effort": {"effort": "high"},
    "autocompact": {"limit": "100k"},
    "forget": {"rule": "shell", "list": "allow"},
    "auto": {"auto": True},
}


@pytest.mark.parametrize("what", CHANGES)
async def test_only_the_owner_reaches_a_change(panel: WebParts, what: str) -> None:
    await _signed_in(panel)
    panel[0].cookies.clear()
    assert (await _change(panel, what, **CHANGES[what])).status_code == 401
    assert not panel[4].files.settings_path("web:a").exists()


@pytest.mark.parametrize("what", CHANGES)
async def test_a_change_to_an_unknown_chat_is_refused(
    panel: WebParts, what: str
) -> None:
    await _signed_in(panel)
    answer = await _change(panel, what, "web:nobody", **CHANGES[what])
    assert answer.status_code == 404


@pytest.mark.parametrize("what", CHANGES)
async def test_a_finished_chat_is_shown_and_never_changed(
    panel: WebParts, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    await _signed_in(panel)

    async def finished() -> set[str]:
        return {"web:a"}

    monkeypatch.setattr(panel[4].squads, "finished", finished)

    assert (await _panel(panel))["finished"] is True
    answer = await _change(panel, what, **CHANGES[what])
    assert (answer.status_code, "finished" in answer.text) == (409, True)
    assert panel[4].peek("web:a") is None
    assert not panel[4].files.settings_path("web:a").exists()


@pytest.mark.parametrize("what", sorted(CHANGES.keys() - {"instructions", "forget"}))
async def test_a_broken_settings_file_is_never_overwritten(
    panel: WebParts, what: str
) -> None:
    await _signed_in(panel)
    path = panel[4].files.settings_path("web:a")
    path.parent.mkdir(parents=True)
    path.write_text("ask: [shell\n")
    body = await _panel(panel)
    assert body["locked"] is True
    assert str(path) in body["notices"][0]
    answer = await _change(panel, what, **CHANGES[what])
    # No compactor runs in this app, so that limit is refused before the file is.
    assert answer.status_code == 409
    assert path.read_text() == "ask: [shell\n"


async def test_reading_the_settings_starts_no_session(panel: WebParts) -> None:
    await _signed_in(panel)
    await _panel(panel)
    assert panel[4].peek("web:a") is None


async def test_groups_are_added_and_removed_one_at_a_time(panel: WebParts) -> None:
    await _signed_in(panel)
    files = panel[4].files

    assert (await _change(panel, "groups", add="texting")).status_code == 200
    assert files.tools("web:a") == {"set": ["full", "texting"]}
    assert (await _change(panel, "groups", remove="full")).status_code == 200
    assert files.tools("web:a") == {"set": "texting"}
    assert _states(await _panel(panel))["shell"] == "off"

    assert (await _change(panel, "groups", add="nosuch")).status_code == 400
    assert (await _change(panel, "groups")).status_code == 400
    both = await _change(panel, "groups", add="basic", remove="texting")
    assert both.status_code == 400
    assert files.tools("web:a") == {"set": "texting"}


async def test_taking_the_last_group_away_leaves_no_tools_not_every_tool(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    assert (await _change(panel, "groups", remove="full")).status_code == 200
    body = await _panel(panel)
    assert body["groups"] == []
    assert set(_states(body).values()) == {"off"}


async def test_a_powerful_group_waits_for_a_yes_where_there_are_other_people(
    others: WebParts,
) -> None:
    files = others[4].files
    asked = await _change(others, "groups", STRANGER, add="files")
    assert "reading files" in asked.text
    assert files.tools(STRANGER) is None
    stale = await _change(others, "groups", STRANGER, add="files", agreed="Sure?")
    assert stale.text == asked.text
    assert files.tools(STRANGER) is None

    agreed = await _change(others, "groups", STRANGER, add="files", agreed=asked.text)
    assert (agreed.status_code, agreed.text) == (200, "")
    assert files.tools(STRANGER) == {"set": ["texting", "files"]}
    body = (await _get(others, STRANGER)).json()
    assert body["steer"] == [{"group": "files", "words": ["reading files"]}]
    assert _rows(body)["read_file"]["groups"] == ["files"]
    # The owner's own chat has nobody to ask about.
    assert (await _change(others, "groups", add="files")).text == ""


async def test_the_owner_may_add_a_group_the_chats_maker_lacks(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    manager = panel[4]
    await panel[3].ensure_session("web:maker", "web")
    manager.files.set_tools_list("web:maker", ["texting"])
    manager.files.set_tools_list("web:a", ["texting"])
    await manager.set_made_by("web:a", "web:maker")

    assert (await _change(panel, "groups", add="developer")).status_code == 200
    body = await _panel(panel)
    assert [group["name"] for group in body["groups"]] == ["texting", "developer"]
    assert body["made_by"] == "web:maker"


async def test_a_powerful_tool_waits_for_a_yes_where_there_are_other_people(
    others: WebParts,
) -> None:
    asked = await _change(others, "tool", STRANGER, tools={"shell": "on"})
    assert "terminal commands" in asked.text
    assert others[4].files.tools(STRANGER) is None
    assert await _agreeing(others, "tool", tools={"shell": "on"}) == ""
    assert _states((await _get(others, STRANGER)).json())["shell"] == "on"
    # It has the tool now, so Ask gives nothing new; On after it does, as an Undo may.
    narrower = await _change(others, "tool", STRANGER, tools={"shell": "ask"})
    assert narrower.text == ""
    wider = await _change(others, "tool", STRANGER, tools={"shell": "on"})
    assert "terminal commands" in wider.text


async def test_a_group_that_brings_back_sending_unasked_waits_for_a_yes(
    others: WebParts,
) -> None:
    files, words = others[4].files, "messaging your own chats without asking"
    files.set_tools_list(STRANGER, ["texting", "files"])
    files.set_tools(STRANGER, {"send_msg": ["unasked"]})
    await _change(others, "groups", STRANGER, remove="texting")
    # What is left of it shows, so it can be undone, which asks nothing.
    row = _rows((await _get(others, STRANGER)).json())["send_msg"]
    assert (row["state"], row["changed"]) == ("off", True)
    asked = (await _change(others, "groups", STRANGER, add="texting")).text
    assert words in asked and "send_msg" in asked
    assert files.tools(STRANGER) == {"set": "files", "unasked": ["send_msg"]}

    undo = await _change(others, "tool", STRANGER, tools={"send_msg": "default"})
    assert (undo.status_code, undo.text) == (200, "")
    assert files.tools(STRANGER) == {"set": "files"}
    assert (await _change(others, "groups", STRANGER, add="texting")).text == ""


async def test_undoing_an_ask_waits_for_a_yes_where_there_are_other_people(
    others: WebParts,
) -> None:
    files = others[4].files
    files.set_tools_list(STRANGER, ["files"])
    asks = await _change(others, "tool", STRANGER, tools={"read_file": "ask"})
    assert asks.text == ""
    assert files.tools(STRANGER) == {"set": "files"}  # the group gives it already
    undo = await _change(others, "tool", STRANGER, tools={"read_file": "default"})
    assert "reading files" in undo.text
    assert files.rules(STRANGER, "ask") == ("read_file",)


async def test_a_tool_a_group_gives_goes_with_the_group(others: WebParts) -> None:
    files = others[4].files
    files.set_tools_list(STRANGER, ["texting", "files"])
    for state in ("off", "on", "ask"):
        await _agreeing(others, "tool", tools={"read_file": state})
    await _change(others, "groups", STRANGER, remove="files")
    assert files.tools(STRANGER) == {"set": "texting"}
    assert _states((await _get(others, STRANGER)).json())["read_file"] == "off"


async def test_a_tool_switched_on_by_itself_is_named_with_what_it_lets_others_do(
    others: WebParts,
) -> None:
    files = others[4].files
    # As an older panel left it: a tool of a group's, added by name too.
    files.set_tools(STRANGER, {"shell": ["on"], "read_file": ["on"]})
    files.set_tools_list(STRANGER, ["files"])
    body = (await _get(others, STRANGER)).json()
    assert [entry for entry in body["steer"] if "tool" in entry] == [
        {"tool": "read_file", "words": ["reading files"]},
        {"tool": "shell", "words": ["terminal commands, which reach past this chat"]},
    ]
    await _change(others, "tool", STRANGER, tools={"shell": "default"})
    assert files.tools(STRANGER) == {"on": ["read_file"], "set": "files"}


async def test_undoing_an_off_of_an_opt_in_tool_shown_here_waits_for_a_yes(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles={"all": ToolProfile(allow=("*",))},
        opt_in=("google",),
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")
    files = parts[4].files
    files.set_tools_list(STRANGER, ["all"])
    parts[4].mcp.set_shown(STRANGER, (MCP_TOOL,))
    assert _states((await _get(parts, STRANGER)).json())[MCP_TOOL] == "on"
    await _change(parts, "tool", STRANGER, tools={MCP_TOOL: "off"})
    undo = await _change(parts, "tool", STRANGER, tools={MCP_TOOL: "default"})
    assert "running actions" in undo.text
    assert _states((await _get(parts, STRANGER)).json())[MCP_TOOL] == "off"


async def test_a_question_names_the_chat_and_what_it_is_for(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    lists = {"crew": ToolProfile(("shell",))}
    parts = build_app(
        engine,
        files=SessionFiles(tmp_path),
        audience=partial(owner_audience, owner_handles=(OWNER,)),
        profiles=lists,
    )[1]
    await _signed_in(parts)
    await parts[3].ensure_session(STRANGER, "imessage")

    tool = await _change(parts, "tool", STRANGER, tools={"shell": "on"})
    assert STRANGER in tool.text and "shell set to On" in tool.text
    reads = await _change(parts, "permissions", STRANGER, chats="all")
    assert STRANGER in reads.text and "chats set to all" in reads.text
    group = await _change(parts, "groups", STRANGER, add="crew")
    assert STRANGER in group.text and "crew" in group.text
    assert group.text.endswith("which newly gives shell.")

    # The group gained a tool since, so that yes covers it no longer.
    lists["crew"] = ToolProfile(("shell", "server:google"))
    parts[4].tool_sets.set_profiles(lists)
    again = await _change(parts, "groups", STRANGER, add="crew", agreed=group.text)
    assert again.text and again.text != group.text
    assert MCP_TOOL in again.text
    assert parts[4].files.tools(STRANGER) is None


async def test_undo_puts_a_tool_back_to_what_the_groups_say(panel: WebParts) -> None:
    await _signed_in(panel)
    await _change(panel, "groups", add="texting")
    await _change(panel, "groups", remove="full")
    for state in ("on", "ask"):
        assert await _tool(panel, state) == 200
        assert _rows(await _panel(panel))["shell"]["changed"] is True
        assert await _tool(panel, "default") == 200
        row = _rows(await _panel(panel))["shell"]
        assert (row["state"], row["changed"]) == ("off", False)
    assert panel[4].files.tools("web:a") == {"set": "texting"}


async def test_undoing_an_off_that_gives_a_powerful_tool_back_waits_for_a_yes(
    others: WebParts,
) -> None:
    others[4].files.set_tools_list(STRANGER, ["files"])
    off = await _change(others, "tool", STRANGER, tools={"read_file": "off"})
    assert off.text == ""
    back = await _change(others, "tool", STRANGER, tools={"read_file": "default"})
    assert "reading files" in back.text


async def test_reading_all_chats_waits_for_a_yes_where_there_are_other_people(
    others: WebParts,
) -> None:
    files = others[4].files
    asked = await _change(others, "permissions", STRANGER, chats="all")
    assert "reading all your chats" in asked.text
    assert files.permissions(STRANGER).chats is None
    assert await _agreeing(others, "permissions", chats="all") == ""
    assert files.permissions(STRANGER).chats == "all"

    files.set_tools_list(STRANGER, ["reader"])
    assert (await _change(others, "permissions", STRANGER, chats="own")).text == ""
    body = (await _get(others, STRANGER)).json()
    # The chat's own setting beats its groups, until it is undone.
    assert body["permissions"]["chats"] == {
        "set": "own",
        "now": "own",
        "from": ["reader"],
    }
    undo = await _change(others, "permissions", STRANGER, chats="")
    assert "reading all your chats" in undo.text
    assert files.permissions(STRANGER).chats == "own"


async def test_the_internet_without_asking_waits_for_a_yes_with_other_people(
    others: WebParts,
) -> None:
    files, words = others[4].files, "using the internet from the terminal"
    narrower = await _change(others, "permissions", STRANGER, internet="no")
    assert narrower.text == ""
    asked = await _change(others, "permissions", STRANGER, internet="yes")
    assert words in asked.text
    assert files.permissions(STRANGER).internet == "no"
    assert await _agreeing(others, "permissions", internet="yes") == ""
    assert files.permissions(STRANGER).internet == "yes"

    # A group that holds only permissions is one a chat can be given, after a yes.
    await _change(others, "permissions", STRANGER, internet="")
    assert words in (await _change(others, "groups", STRANGER, add="online")).text
    assert await _agreeing(others, "groups", add="online") == ""
    body = (await _get(others, STRANGER)).json()
    assert body["permissions"]["internet"] == {
        "set": None,
        "now": "yes",
        "from": ["online"],
    }


async def test_a_chat_is_renamed_in_the_chat_list_and_named_back(
    panel: WebParts,
) -> None:
    await _signed_in(panel)

    async def listed() -> object:
        rows = (await panel[0].get("/sessions")).json()
        return next(row for row in rows if row["thread"] == "web:a").get("name")

    assert (await _change(panel, "name", name=" Trip \n to Rome ")).status_code == 200
    assert await listed() == (await _panel(panel))["name"] == "Trip to Rome"
    for refused in ("Main", "new chat", "\u200b"):
        assert (await _change(panel, "name", name=refused)).status_code == 400
    assert await listed() == "Trip to Rome"
    assert (await _change(panel, "name", name="")).status_code == 200
    assert await listed() is None


async def test_the_main_chat_keeps_its_name(panel: WebParts) -> None:
    await _signed_in(panel)
    await panel[3].ensure_session("web:main", "web")
    assert (await _change(panel, "name", "web:main", name="x")).status_code == 409


async def test_instructions_are_saved_unless_the_file_changed_since(
    panel: WebParts,
) -> None:
    await _signed_in(panel)
    path = panel[4].files.instructions_path("web:a")
    saved = await _change(panel, "instructions", text="Be brief.", before="")
    assert saved.status_code == 200
    assert (await _panel(panel))["instructions"] == {
        "text": "Be brief.",
        "problem": None,
    }
    path.write_text("Written elsewhere.\n")
    late = await _change(panel, "instructions", text="Mine.", before="Be brief.")
    assert (late.status_code, "changed since" in late.text) == (409, True)
    assert path.read_text() == "Written elsewhere.\n"
    long = await _change(
        panel, "instructions", text="x" * 8001, before="Written elsewhere."
    )
    assert (long.status_code, "8000" in long.text) == (409, True)
    path.write_bytes(b"\xff\xfe")
    unread = await _change(panel, "instructions", text="Mine.", before="")
    assert (unread.status_code, "could not be read" in unread.text) == (409, True)
    assert path.read_bytes() == b"\xff\xfe"


async def test_model_and_effort_are_set_and_put_back(panel: WebParts) -> None:
    await _signed_in(panel)

    async def shown() -> tuple[object, object]:
        body = await _panel(panel)
        assert body["default_model"] == "default-model"
        return body["model"], body["effort"]

    assert (await _change(panel, "model", model="fast")).status_code == 200
    assert (await _change(panel, "effort", effort="high")).status_code == 200
    assert await shown() == ("fast", "high")
    unknown = await _change(panel, "model", model="fsat")
    assert (unknown.status_code, "unknown model" in unknown.text) == (409, True)
    assert (await _change(panel, "effort", effort="very high")).status_code == 400
    assert await shown() == ("fast", "high")
    assert (await _change(panel, "model", model="")).status_code == 200
    assert (await _change(panel, "effort", effort="")).status_code == 200
    assert await shown() == (None, None)


async def test_a_limit_is_read_as_autocompact_reads_it(
    panel: WebParts, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _signed_in(panel)
    asked: list[object] = []

    async def limit(_m: object, _t: str, _c: str, setting: object) -> str:
        asked.append(setting)
        return "This chat is now shortened at 100k tokens."

    # Compaction needs a model's window; the command's own tests cover the save.
    monkeypatch.setattr("chief.web.settings_routes.set_chat_limit", limit)
    for text in ("100", "40%", ""):
        answer = await _change(panel, "autocompact", limit=text)
        assert (answer.status_code, "100k" in answer.text) == (200, True)
    assert asked == [100_000, 0.4, None]
    assert (await _change(panel, "autocompact", limit="lots")).status_code == 400
    panel[4].files.set("web:a", "autocompact", 0.4)
    assert (await _panel(panel))["autocompact"] == "40%"


@pytest.mark.parametrize("what", ["model", "effort", "autocompact"])
async def test_a_change_to_a_chat_being_deleted_says_so(
    panel: WebParts, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    await _signed_in(panel)
    store, manager = panel[3], panel[4]
    erase = store.delete_session
    reached, go = asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:
        reached.set()
        await go.wait()
        return await erase(*args, **kwargs)

    monkeypatch.setattr(store, "delete_session", held)
    deleting = asyncio.ensure_future(manager.delete("web:a"))
    await reached.wait()
    changing = asyncio.ensure_future(_change(panel, what, **CHANGES[what]))
    # Until the change waits on the lock the delete holds.
    while not manager._create_lock._waiters:
        await asyncio.sleep(0.001)
    go.set()

    assert await deleting
    answer = await changing
    assert (answer.status_code, answer.text) == (409, "this chat was deleted")
    assert await store.channel("web:a") is None


async def test_a_tool_a_changed_full_leaves_out_is_put_on_in_one_chat(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    full = ToolProfile(("*",), ("shell",))
    panel = build_app(engine, files=SessionFiles(tmp_path), profiles={"full": full})[1]
    await _signed_in(panel)
    files = panel[4].files
    body = await _panel(panel)
    assert _states(body)["shell"] == "off"

    assert await _tool(panel, "on") == 200
    assert _states(await _panel(panel))["shell"] == "on"
    assert files.tools("web:a") == {"on": ["shell"]}
    assert await _tool(panel, "default") == 200
    assert files.tools("web:a") is None
    # One that is as full has it needs no word of its own, so it still follows full.
    assert await _tool(panel, "on") == 200
    assert await _tool(panel, "off") == 200
    assert await _tool(panel, "off", tool="read_file") == 200
    assert await _tool(panel, "on", tool="read_file") == 200
    assert files.tools("web:a") is None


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
