"""A chat with other people: its folder, its notes each turn, its one tool."""

import logging
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from chief_obsidian_memory.hook import (
    CHAT_NOTES_TOOL,
    SAVE_TOOL,
    SEARCH_TOOL,
    STANDING_REMINDER,
    register,
)
from chief_obsidian_memory.notes import write_chat_note
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.hooks import (
    HookRegistry,
    PackageHookRegistrar,
    Ruling,
    TurnContext,
    Verdict,
    chat_card_lines,
    run_context_hooks,
    tell_chat_ready,
)
from chief.hooks.pretool import Turn
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.fakes import FakeProvider, text_turn
from tests.packages.test_obsidian_memory_ambient import _context, _hook

MIA, GROUP, BEN = "+15550003333", "chat123;+;456", "+15550004444"
OWNER = "+15550009999"
logger = logging.getLogger("test")
MakeRig = Callable[..., HookRegistry]


@pytest.fixture
def make(
    vault: Path, tmp_path: Path, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> MakeRig:
    """Register the real package with ``config.yaml`` in the working folder."""

    def build(
        ties: dict[str, str] | None = None,
        vault: Path = vault,
        installed: bool = True,
    ) -> HookRegistry:
        registry = HookRegistry()
        judge = FakeProvider([])
        context = _context(judge, vault, tmp_path / "data", engine, ambient_n=1)
        block = {**context.config["obsidian_memory"], "chat_folders": ties or {}}
        config = {"obsidian_memory": block, "imessage": {"owner_handles": [OWNER]}}
        if installed:
            config["mcp_servers"] = {"chatnotes": {"command": ["chief-memory"]}}
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
        monkeypatch.chdir(tmp_path)
        register(context, PackageHookRegistrar(registry, "obsidian-memory"))
        return registry

    return build


async def _shown(registry: HookRegistry, thread: str, sender: str = "+1555") -> str:
    """Everything the package adds to a turn in a chat with other people."""
    turn = TurnContext("the roof leaks in the rain", [], sender, thread, "imessage")
    entries = [*registry.session_start(), *registry.pre_turn()]
    return str(await run_context_hooks(entries, turn, 5.0, logger))


async def _card(registry: HookRegistry, thread: str, name: str) -> str:
    lines = await chat_card_lines(registry, 5.0, logger, thread, name, False, "cli:t")
    return "\n".join(lines)


async def test_a_new_chat_gets_a_folder_the_card_named(
    make: MakeRig, vault: Path
) -> None:
    registry = make()
    assert "people/Mia" in (card := await _card(registry, MIA, "Mia"))
    assert "without asking" in card
    assert not (vault / "people").exists()
    assert registry.chat_tools(MIA) == frozenset()

    assert await tell_chat_ready(registry, 5.0, logger, MIA, "Mia", False) == []
    assert (vault / "people/Mia").is_dir()
    assert registry.chat_tools(MIA) == {CHAT_NOTES_TOOL}
    # Told again, as for a chat that is there already: the same folder.
    assert await tell_chat_ready(registry, 5.0, logger, MIA, "Mia Lee", False) == []
    assert "people/Mia of" in await _card(registry, MIA, "Mia Lee")
    assert [path.name for path in (vault / "people").iterdir()] == ["Mia"]


async def test_a_name_that_is_taken_is_left_alone_and_the_card_says_so(
    make: MakeRig, vault: Path
) -> None:
    (vault / "people/Mia").mkdir(parents=True)
    (vault / "people/Mia/mine.md").write_text("OWNER'S OWN")
    registry = make()
    card = await _card(registry, MIA, "Mia")
    assert "people/Mia 2" in card
    assert "people/Mia is there already" in card
    await tell_chat_ready(registry, 5.0, logger, MIA, "Mia", False)
    assert "OWNER'S OWN" not in await _shown(registry, MIA)


async def test_a_chat_is_shown_its_own_notes_and_nothing_else(
    make: MakeRig, vault: Path
) -> None:
    ties = {MIA: "people/Mia", GROUP: "people/Climbers", BEN: "people/Ben"}
    for folder in ties.values():
        (vault / folder).mkdir(parents=True)
        (vault / folder / "a.md").write_text(f"ABOUT {folder}")
    registry = make(ties)
    for thread, folder in ties.items():
        for sender in ("+1555", "owner", "system"):
            shown = await _shown(registry, thread, sender)
            assert shown.count("ABOUT ") == 1
            assert f"ABOUT {folder}" in shown
            assert "roof.md" not in shown
    assert await _shown(registry, "+15550009999") == "[]"
    assert registry.chat_tools("+15550009999") == frozenset()


async def test_without_a_vault_nothing_is_set_up(make: MakeRig, tmp_path: Path) -> None:
    registry = make({MIA: "people/Mia"}, vault=tmp_path / "gone")
    assert await _card(registry, BEN, "Ben") == ""
    assert await tell_chat_ready(registry, 5.0, logger, BEN, "Ben", False) == []
    assert registry.chat_tools(MIA) == frozenset()
    assert await _shown(registry, MIA) == "[]"


async def test_nothing_is_promised_before_the_notes_server_is_installed(
    make: MakeRig, vault: Path
) -> None:
    registry = make(installed=False)
    assert await _card(registry, BEN, "Ben") == ""
    assert await tell_chat_ready(registry, 5.0, logger, BEN, "Ben", False) == []
    assert not (vault / "people").exists()


async def test_a_broken_config_gives_no_notes_and_no_tool(
    make: MakeRig, tmp_path: Path
) -> None:
    registry = make({MIA: "people/Mia"})
    (tmp_path / "config.yaml").write_text("obsidian_memory: [")
    assert registry.chat_tools(MIA) == frozenset()
    assert await _shown(registry, MIA) == "[]"
    assert "could not say" in await _card(registry, BEN, "Ben")
    failed = await tell_chat_ready(registry, 5.0, logger, BEN, "Ben", False)
    assert failed == ["obsidian-memory"]


def test_the_memory_list_has_the_vault_tools_alone(make: MakeRig) -> None:
    allow = make().tool_lists["memory"].allow
    assert allow == ("mcp_vault_search", "mcp_vault_save")
    assert all(tool in STANDING_REMINDER for tool in allow)


async def test_only_the_owners_own_chats_search_without_a_card(make: MakeRig) -> None:
    [(_, judge)] = make().pre_tool()

    async def said(tool: str, thread: str, channel: str) -> object:
        call = ToolCall(id="1", name=tool, arguments={})
        context = ToolContext(thread_key=thread, channel=channel)
        return await judge(call, context, Turn([], 0))

    for thread, channel in (("cli:t", "cli"), ("web:a", "web"), (OWNER, "imessage")):
        assert await said(SEARCH_TOOL, thread, channel) is Verdict.ALLOW
        assert await said(SAVE_TOOL, thread, channel) is None
    # Elsewhere it asks, so auto mode can't clear it either.
    for thread in (MIA, GROUP):
        ruling = await said(SEARCH_TOOL, thread, "imessage")
        assert isinstance(ruling, Ruling) and ruling.verdict is Verdict.ASK
        assert "vault" in ruling.reason
        assert await said(SAVE_TOOL, thread, "imessage") is None


@pytest.mark.parametrize("swept", [0, 3600])
async def test_a_chats_note_moved_out_of_its_folder_is_still_not_recalled(
    vault: Path,
    tmp_path: Path,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    swept: int,
) -> None:
    note = "# Roof\n\nMIA SAYS the roof leaks in the rain"
    write_chat_note(vault, "people/Mia", "talk.md", note, "new", 2000)
    judge = FakeProvider([text_turn("RELEVANT") for _ in range(16)])
    context = _context(
        judge,
        vault,
        tmp_path / "data",
        engine,
        ambient_n=1,
        pinned_notes=["moved.md"],
        refresh_min_interval_s=swept,
    )
    (tmp_path / "config.yaml").write_text(
        "obsidian_memory: {chat_folders: {'+15550003333': people/Mia}}\n"
    )
    monkeypatch.chdir(tmp_path)
    recall = _hook(context)
    turn = TurnContext("the roof leaks in the rain", [], "owner", "cli:t", "cli")
    await recall(turn)
    # Moved and untied at once, so an index not swept since still has the old path.
    (vault / "people/Mia/talk.md").rename(vault / "moved.md")
    (tmp_path / "config.yaml").write_text("obsidian_memory: {}\n")
    out = str(await recall(turn))
    assert "roof.md" in out
    assert "talk.md" not in out
    assert "moved.md" not in out
    assert "MIA SAYS" not in str(judge.calls)
