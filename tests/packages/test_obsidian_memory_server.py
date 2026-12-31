"""The package's MCP servers, run for real: which chat may read and write what."""

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief.mcpclient.config import ServerConfig
from chief.mcpclient.manager import McpManager
from chief.provider.base import ToolCall
from chief.tools import ToolRegistry
from chief.tools.registry import ToolContext

OWNER, MIA, BEN, GROUP = "+15550009999", "+15550003333", "+15550004444", "chat1;+;2"
TIES = {MIA: "people/Mia", BEN: "people/Ben", GROUP: "people/Climbers"}
PROGRAM = str(Path(sys.executable).parent / "chief-memory")


class Rig:
    def __init__(self, root: Path, vault: Path, registry: ToolRegistry) -> None:
        self.root, self.vault, self._registry = root, vault, registry

    async def call(self, thread: str, tool: str, /, **arguments: Any) -> str:
        channel = "cli" if thread.startswith("cli:") else "imessage"
        context = ToolContext(thread_key=thread, channel=channel)
        call = ToolCall(id="1", name=tool, arguments=arguments)
        return str(await self._registry.dispatch(call, context))

    async def write(self, chat: str, file: str, text: str, /, **more: Any) -> str:
        return await self.call(
            chat, "mcp_chatnotes_write", file=file, text=text, **more
        )


@pytest.fixture
async def rig(vault: Path, tmp_path: Path, embedder: Any) -> AsyncIterator[Rig]:
    for thread, folder in TIES.items():
        (vault / folder).mkdir(parents=True)
        (vault / folder / "a.md").write_text(f"# Tea\n\nTEA WORDS OF {thread}\n")
    block = {
        "vault_paths": [str(vault)],
        "writable_paths": ["inbox/", "people"],
        "chat_folders": TIES,
        "refresh_min_interval_s": 0,
    }
    config = {"obsidian_memory": block, "imessage": {"owner_handles": [OWNER]}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    registry = ToolRegistry()
    manager = McpManager(registry)
    for name, command in (("chatnotes", "serve-chat-notes"), ("vault", "serve-vault")):
        await manager.connect(
            ServerConfig(
                name=name,
                command=(PROGRAM, command),
                cwd=str(tmp_path),
                session_context=True,
            )
        )
    try:
        yield Rig(tmp_path, vault, registry)
    finally:
        await manager.stop()


async def test_a_chat_writes_only_in_its_own_folder(rig: Rig) -> None:
    assert "Saved b.md" in await rig.write(MIA, "b.md", "Likes tea")
    assert "Saved b.md" in await rig.write(GROUP, "b.md", "Climbs on Mondays")
    for folder, said in (("Mia", "Likes tea"), ("Climbers", "Climbs on Mondays")):
        held = (rig.vault / f"people/{folder}/b.md").read_text()
        assert held == f'---\nfrom_chat_with_someone_else: "{folder}"\n---\n{said}\n'
    before = {p: p.read_text() for p in rig.vault.rglob("*.md")}
    names = ["../Ben/a.md", str(rig.vault / "people/Ben/a.md"), "people/Ben/a.md"]
    for name in names:
        for mode in ("new", "append", "replace"):
            said = await rig.write(MIA, name, "x", mode=mode)
            assert "plain name" in said
    # No argument names another chat, and one slipped in changes nothing.
    await rig.write(MIA, "c.md", "mine", thread=BEN, folder="people/Ben")
    after = {p: p.read_text() for p in rig.vault.rglob("*.md")}
    assert set(after) - set(before) <= {rig.vault / "people/Mia/c.md"}
    assert {p: after[p] for p in before} == before


async def test_a_chat_without_a_folder_writes_nothing(rig: Rig) -> None:
    assert "no notes folder" in await rig.write("+15550001234", "a.md", "x")
    assert "no notes folder" in await rig.write("cli:t", "a.md", "x")


async def test_an_owner_search_marks_what_other_people_said(rig: Rig) -> None:
    for thread in ("cli:t", OWNER):
        found = await rig.call(thread, "mcp_vault_search", query="tea words", k=20)
        for other in TIES:
            assert f"TEA WORDS OF {other}" in found
        assert found.count("a note about a chat with other people") == len(TIES)
        # A note of the owner's own is there too, outside every frame.
        own = await rig.call(thread, "mcp_vault_search", query="roof leak", k=1)
        assert own.startswith("roof.md")


async def test_a_chat_given_the_vault_still_sees_no_other_chats_notes(rig: Rig) -> None:
    for thread, other in ((MIA, BEN), (GROUP, MIA), ("+15550001234", MIA)):
        found = await rig.call(thread, "mcp_vault_search", query="tea words", k=20)
        assert (f"TEA WORDS OF {thread}" in found) is (thread in TIES)
        assert f"TEA WORDS OF {other}" not in found
        assert "roof.md" in found
    said = await rig.call(MIA, "mcp_vault_save", path="people/ben/x.md", text="x")
    assert "own notes folder" in said
    assert not (rig.vault / "people/ben/x.md").exists()


async def test_a_chat_with_other_people_saves_only_in_its_own_folder(
    rig: Rig,
) -> None:
    async def save(chat: str, path: str) -> str:
        return await rig.call(chat, "mcp_vault_save", path=path, text="MIA SAID SO")

    refused = "only in its own notes folder"
    for path in (
        "inbox/x.md",
        "x.md",
        "people/x.md",
        "people/Ben/x.md",
        "people/mia/x.md",
        "people/Mia/sub/x.md",
    ):
        assert refused in await save(MIA, path), path
    assert refused in await save("+15550001234", "inbox/x.md")
    assert not list(rig.vault.rglob("x.md"))
    assert "Saved x.md" in await save(MIA, "people/Mia/x.md")
    found = await rig.call(OWNER, "mcp_vault_search", query="mia said so", k=20)
    [hit] = [part for part in found.split("\n\n[untrusted") if "MIA SAID SO" in part]
    assert "a note about a chat with other people" in hit


async def test_a_chats_note_stays_marked_in_a_renamed_folder(rig: Rig) -> None:
    await rig.write(MIA, "b.md", "MIA SAID SO")
    (rig.vault / "people/Mia").rename(rig.vault / "inbox-mia")
    found = await rig.call(OWNER, "mcp_vault_search", query="mia said so", k=20)
    [hit] = [part for part in found.split("\n\n[untrusted") if "MIA SAID SO" in part]
    assert "a note about a chat with other people" in hit
    for chat in (MIA, BEN):
        found = await rig.call(chat, "mcp_vault_search", query="mia said so", k=20)
        assert "MIA SAID SO" not in found


async def test_saving_follows_writable_paths(rig: Rig, tmp_path: Path) -> None:
    async def save(path: str) -> str:
        return await rig.call("cli:t", "mcp_vault_save", path=path, text="# Rome\nGo")

    assert "Saved inbox/trips/Rome.md" in await save("inbox/trips/Rome.md")
    assert (rig.vault / "inbox/trips/Rome.md").read_text() == "# Rome\nGo\n"
    assert "there already" in await save("inbox/trips/Rome.md")
    outside = tmp_path / "outside"
    outside.mkdir()
    (rig.vault / "inbox/link").symlink_to(outside)
    for path in (
        "roof.md",
        "inboxes/a.md",
        "inbox/../roof2.md",
        "/tmp/a.md",
        "inbox/.obsidian/a.md",
        "inbox/link/a.md",
        "inbox/a.txt",
        "inbox",
    ):
        assert "Saved" not in await save(path), path
    assert list(outside.iterdir()) == []
    config = yaml.safe_load((rig.root / "config.yaml").read_text())
    config["obsidian_memory"]["writable_paths"] = []
    (rig.root / "config.yaml").write_text(yaml.safe_dump(config))
    assert "opened no folder" in await save("inbox/b.md")


async def test_a_config_that_can_not_be_read_is_not_quoted(rig: Rig) -> None:
    (rig.root / "config.yaml").write_text("token: SECRET: [")
    said = await rig.write(MIA, "b.md", "x")
    assert "can't be read" in said
    assert "SECRET" not in said


async def test_a_call_that_does_not_say_which_chat_is_refused(
    vault: Path, tmp_path: Path
) -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    await manager.connect(
        ServerConfig(
            name="chatnotes", command=(PROGRAM, "serve-chat-notes"), cwd=str(tmp_path)
        )
    )
    try:
        rig = Rig(tmp_path, vault, registry)
        assert "session_context" in await rig.write(MIA, "a.md", "x")
    finally:
        await manager.stop()
