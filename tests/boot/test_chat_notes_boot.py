"""A chat set up with obsidian-memory installed: its folder, its tool, its notes.

The real daemon, package and MCP servers; Messages.app and the model are the fakes.
"""

import json
import shlex
import sys
from pathlib import Path

import pytest
import yaml

from chief.boot.app import build_app
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import ToolCall
from chief.tools.shell.service import ShellKey, ShellService
from tests.boot.test_app import make_config, web_cockpit
from tests.boot.test_chat_setup_boot import MAIN, MIA, offered
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks
from tests.squads.test_imessage_member_daemon import imessage
from tests.squads.test_squad_daemon import wakes_done
from tests.squads.test_squad_tool import (
    answer,
    next_card,
    open_card,
    results,
    turn,
)

WRITE = "mcp_chatnotes_write"
WAKE = "monitor #1 fired"
PROGRAM = str(Path(sys.executable).parent / "chief-memory")
# As install.sh writes them.
SERVERS = {
    "chatnotes": {
        "command": [PROGRAM, "serve-chat-notes"],
        "cwd": ".",
        "session_context": True,
        "opt_in": True,
    },
    "vault": {
        "command": [PROGRAM, "serve-vault"],
        "cwd": ".",
        "session_context": True,
    },
}


def _install(tmp_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the bundled package, with its config in the instance the daemon runs."""
    installed = tmp_path / "installed.yaml"
    installed.write_text("obsidian-memory:\n  source: bundled\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", installed)
    # No ambient recall: it would ask the scripted model.
    block = {"vault_paths": [str(vault)], "top_k": 0}
    config = {"obsidian_memory": block, "mcp_servers": SERVERS}
    Path("config.yaml").write_text(yaml.safe_dump(config))


async def test_a_new_chat_keeps_notes_of_its_own_and_the_owner_is_not_shown_them(
    tmp_path: Path, sock_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    _install(tmp_path, vault, monkeypatch)
    provider = FakeProvider([text_turn("CLEAN")] * 6)  # the injection screen
    start = {"action": "start", "who": "+1 555-000-3333", "name": "Mia"}
    note = {"file": "about.md", "text": "ALLERGIC to nuts"}
    search = tool_turn("mcp_vault_search", {"query": "roof leak"})
    provider.route("OWNER-ASKS", [search, text_turn("hm")])
    provider.route("SET-UP", [tool_turn("chat_setup", start), text_turn("done")])
    wakes = [tool_turn(WRITE, note), text_turn("noted"), text_turn("ok")]
    provider.route(WAKE, wakes)
    async with web_cockpit(
        tmp_path,
        sock_path,
        provider,
        mcp_servers=SERVERS,
        # As install.sh approves: a search is the package's hook to clear.
        gate_approved=(WRITE,),
        **imessage(store.path),
    ) as (app, client, _frames):
        going = turn(app, MAIN, "SET-UP a chat with Mia")
        card = await next_card(app, MAIN)
        assert "people/Mia" in open_card(app, MAIN, card).question
        assert not (vault / "people").exists()
        answer(app, MAIN, f"yes {card}")
        await going

        ticks = Ticks(app)
        store.add_message(MIA, "no nuts please", chat=MIA)
        await ticks.wait(MIA)
        held = (vault / "people/Mia/about.md").read_text()
        stamp = '---\nfrom_chat_with_someone_else: "Mia"\n---\n'
        assert held == stamp + "ALLERGIC to nuts\n"
        # On the texting list, which has no MCP tool, and with no card.
        tools = offered(provider, WAKE)
        assert WRITE in tools
        assert not {"mcp_vault_search", "mcp_vault_save"} & tools
        assert any("Saved about.md" in said for said in await results(app, MIA))

        store.add_message(MIA, "and-dessert?", chat=MIA)
        await ticks.wait(MIA, 2)
        asked = [c for c in provider.calls if WAKE in json.dumps(c)][-1]
        assert "and-dessert" in json.dumps(asked)
        [block] = [
            m for m in asked if '<hook source="obsidian-memory">' in str(m["content"])
        ]
        assert "ALLERGIC to nuts" in block["content"]

        await turn(app, MAIN, "OWNER-ASKS about nuts")
        # The search ran in the owner's chat with no card.
        assert any("roof.md" in said for said in await results(app, MAIN))
        owners = [c for c in provider.calls if "OWNER-ASKS" in json.dumps(c)][0]
        assert "ALLERGIC" not in json.dumps(owners)
        tools = offered(provider, "OWNER-ASKS")
        assert WRITE not in tools
        assert {"mcp_vault_search", "mcp_vault_save"} <= tools

        # Adding the package's group to their chat asks first.
        add = {"thread": MIA, "add": "memory"}
        asked_first = await client.post("/settings/groups", json=add)
        assert asked_first.text.startswith("Other people in "), asked_first.text
        assert "mcp_vault_search" in asked_first.text
        panel = (await client.get("/settings", params={"thread": MIA})).json()
        assert [g["name"] for g in panel["groups"]] == ["texting"]
        # After a yes the steer box goes on saying it.
        yes = {**add, "agreed": asked_first.text}
        assert (await client.post("/settings/groups", json=yes)).text == ""
        panel = (await client.get("/settings", params={"thread": MIA})).json()
        assert "memory" in [entry.get("group") for entry in panel["steer"]]
        await wakes_done(app)


async def test_setting_up_a_chat_that_is_there_already_ties_it(
    tmp_path: Path, sock_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    _install(tmp_path, vault, monkeypatch)
    provider = FakeProvider([])
    start = {"action": "start", "who": "+1 555-000-3333", "name": "Mia"}
    provider.route("SET-UP", [tool_turn("chat_setup", start), text_turn("done")])
    async with web_cockpit(tmp_path, sock_path, provider, **imessage(store.path)) as (
        app,
        _client,
        _frames,
    ):
        await app.store.ensure_session(MIA, "imessage")
        going = turn(app, MAIN, "SET-UP notes for Mia")
        card = await next_card(app, MAIN)
        assert "people/Mia" in open_card(app, MAIN, card).question
        answer(app, MAIN, f"yes {card}")
        await going
        block = yaml.safe_load(Path("config.yaml").read_text())["obsidian_memory"]
        assert block["chat_folders"] == {MIA: "people/Mia"}
        assert (vault / "people/Mia").is_dir()


SECRETS = ["SECRET-PLAN", "ALLERGIC", "INDEX-CANARY"]
NAMES = ["private.md", "about.md", "canary.db"]


def _plant_notes(tmp_path: Path, vault: Path) -> list[Path]:
    """Write the owner's notes and the package's index, as a boot leaves them."""
    index = tmp_path / "data/hooks/obsidian-memory/index"
    index.mkdir(parents=True, exist_ok=True)
    (index / "canary.db").write_text("INDEX-CANARY")
    (vault / "private.md").write_text("SECRET-PLAN")
    (vault / "people/Mia").mkdir(parents=True, exist_ok=True)
    (vault / "people/Mia/about.md").write_text("ALLERGIC to nuts")
    return [vault / "private.md", vault / "people/Mia/about.md", index / "canary.db"]


async def _shown(
    service: ShellService,
    key: str | ShellKey,
    notes: list[Path],
    network_cwd: str | None = None,
) -> list[str]:
    """The notes, by content or name, that a shell at this key prints."""
    reading = shlex.join(["cat", *map(str, notes)])
    listing = shlex.join(["ls", "-AR", *sorted({str(note.parent) for note in notes})])
    said = ""
    for command in (reading, listing):
        ran = await service.run(key, command, network_cwd=network_cwd)
        said += ran["stdout"]
    return [text for text in (*SECRETS, *NAMES) if text in said]


async def test_a_chat_with_other_people_cannot_read_the_vault_in_its_shell(
    tmp_path: Path, sock_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _install(tmp_path, vault, monkeypatch)
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    # Made after boot: the walls must hide what the package writes later too.
    notes = _plant_notes(tmp_path, vault)
    service = app.shell_service
    try:
        await app.store.ensure_session(MAIN, "web")
        await app.store.ensure_session(MIA, "imessage")
        assert await _shown(service, MAIN, notes) == [*SECRETS, *NAMES]
        for key in (MIA, ShellKey(MIA, subagents=True), ShellKey(MIA, schedule=1)):
            assert await _shown(service, key, notes) == [], key
        assert await _shown(service, MIA, notes, network_cwd=str(tmp_path)) == []
        # A permission that lets a chat read the others does not unhide the notes.
        path = session_dir(MIA) / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("permissions: {chats: all}\n")
        assert await _shown(service, MIA, notes) == []
        # The owner's own chat, with the other chats cut off, still reads them.
        path = session_dir(MAIN) / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("permissions: {chats: own}\n")
        assert await _shown(service, MAIN, notes) == [*SECRETS, *NAMES]
    finally:
        await app.stop()


DESK = "web:desk"  # an owner chat that, unlike Main, can be deleted


async def test_a_kept_command_keeps_the_walls_of_the_chat_that_made_it(
    tmp_path: Path, sock_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _install(tmp_path, vault, monkeypatch)
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    notes = _plant_notes(tmp_path, vault)
    try:
        await app.store.ensure_session(DESK, "web")
        await app.store.ensure_session(MIA, "imessage")
        owners = await app.cron_service.create(
            description="owner",
            spec="@every 60",
            command="ls",
            wake_channel="web",
            wake_thread=DESK,
        )
        guests = await app.cron_service.create(
            description="guest",
            spec="@every 60",
            command="ls",
            wake_channel="imessage",
            wake_thread=MIA,
        )
        # Both chats are deleted; their commands are kept and run on with no chat.
        await app.store.delete_session(DESK, keep_commands=True)
        await app.store.delete_session(MIA, keep_commands=True)
        owner_shell = ShellKey(None, schedule=owners)
        guest_shell = ShellKey(None, schedule=guests)
        assert await _shown(app.shell_service, owner_shell, notes) == [*SECRETS, *NAMES]
        assert await _shown(app.shell_service, guest_shell, notes) == []
    finally:
        await app.stop()


async def test_a_vault_made_after_boot_is_hidden_from_the_next_shell(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    vault = tmp_path / "made-later"
    _install(tmp_path, vault, monkeypatch)
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    note = vault / "private.md"
    try:
        await app.store.ensure_session(MAIN, "web")
        await app.store.ensure_session(MIA, "imessage")
        # A shell that is already running when the folder appears.
        assert await _shown(app.shell_service, MIA, [note]) == []
        vault.mkdir()
        note.write_text("SECRET-PLAN")
        assert await _shown(app.shell_service, MIA, [note]) == []
        shown = await _shown(app.shell_service, MAIN, [note])
        assert shown == ["SECRET-PLAN", "private.md"]
    finally:
        await app.stop()


async def test_a_chat_with_other_people_cannot_open_the_vault_with_the_file_tools(
    tmp_path: Path, sock_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _install(tmp_path, vault, monkeypatch)
    app = await build_app(make_config(tmp_path, sock_path), provider=FakeProvider([]))
    notes = _plant_notes(tmp_path, vault)

    async def said(thread: str, channel: str, name: str, **args: str) -> str:
        session = await app.dispatcher._manager.get_or_create(thread, channel)
        return await session._tools.dispatch(ToolCall("1", name, args))

    try:
        await app.store.ensure_session(MAIN, "web")
        await app.store.ensure_session(MIA, "imessage")
        path = session_dir(MIA) / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tools: {set: full}\npermissions: {files: any}\n")
        for note in notes:
            read = await said(MIA, "imessage", "read_file", path=str(note))
            assert read.startswith("error:") and "private folder" in read, read
            owners = await said(MAIN, "web", "read_file", path=str(note))
            assert not owners.startswith("error:"), owners
        wrote = await said(
            MIA, "imessage", "write_file", path=str(notes[0]), content="x"
        )
        assert wrote.startswith("error:") and "private folder" in wrote, wrote
        assert notes[0].read_text() == "SECRET-PLAN"
    finally:
        await app.stop()
