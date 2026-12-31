"""A chat set up with obsidian-memory installed: its folder, its tool, its notes.

The real daemon, package and MCP servers; Messages.app and the model are the fakes.
"""

import json
import sys
from pathlib import Path

import pytest
import yaml

from tests.boot.test_app import web_cockpit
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
