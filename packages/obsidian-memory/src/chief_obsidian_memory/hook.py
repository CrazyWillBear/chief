"""The obsidian-memory hooks: ambient recall, a standing reminder, and chats' notes.

``register`` is the package entry point the boot loader calls. It stays light —
config only — and defers every heavy import (the index, the gate, and through
them sqlite-vec/model2vec) to the moment the recall hook actually fires, so boot
never pays for the vector stack. Recall is owner-gated first of all: a non-owner
turn (a monitor/cron ``system`` wake, a stranger) never reaches the vault, save
a ``system`` wake on a thread the owner listed in ``ambient_threads``. Even
there only pointers (path + heading) are injected: pinned notes and excerpts of
note bodies are for owner turns alone, and never in a group chat (a turn
``TurnContext.is_group`` marks True gets pointers even from the owner).

``ambient_threads`` lists *wake sessions*, not content sources: the check is on
the thread a ``system`` wake lands in. Every monitor or schedule whose wake
targets a listed thread gets recall, whichever thread its triggering text came
from (a stranger's chat included), and that text is the recall query. Pinned notes
(``pinned_notes``) ride every owner turn, ignoring the ``ambient_n`` cadence. A note
of a chat with other people, by its folder or its stamp (``folders``), is never
recalled or pinned.

A chat with other people gets the notes of its own folder instead, every turn, and
nothing else of the vault. It is tied to a new folder when it is set up.

The relevance gate is core's classifier primitive, reached through
``context.classifier`` — the package configures no judge model of its own, so
the prompt lives in an owner-editable ``classifiers/memory-relevance.md``.
Recall is tiered by the gate's 0-1 score: pointers (path + heading) by default,
and a capped excerpt of the chunk only above ``inject_threshold``; see ``judge``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from chief.config import load_config
from chief.hooks import Ruling, Verdict
from chief.policy import owner_audience
from chief_obsidian_memory.config import (
    WAKE_SENDERS,
    MemorySettings,
    first_vault,
    index_home_for,
)
from chief_obsidian_memory.folders import (
    ChatFolders,
    FolderError,
    planned_folder,
    tie,
)
from chief_obsidian_memory.notes import notes_block
from chief_obsidian_memory.pinned import pinned_block

if TYPE_CHECKING:
    from chief.hooks import HookContext, PackageHookRegistrar, TurnContext
    from chief.hooks.pretool import Turn
    from chief.provider.base import ToolCall
    from chief.tools import ToolContext
    from chief_obsidian_memory.retrieval import SearchHit

logger = logging.getLogger(__name__)

# As install.sh names the two servers of ``server.py`` in config.yaml.
CHAT_NOTES_TOOL = "mcp_chatnotes_write"
SEARCH_TOOL = "mcp_vault_search"
SAVE_TOOL = "mcp_vault_save"

STANDING_REMINDER = (
    f"You keep an Obsidian memory vault. To recall, call `{SEARCH_TOOL}`; to save a "
    f"durable fact the owner shares, call `{SAVE_TOOL}` (it writes only in the "
    "folders the owner opened for you). If you have no such tools but a `shell`, "
    '`uv run --project "$CHIEF_CODE" chief-memory search "<query>"` recalls too. '
    "See the obsidian-memory skill."
)


def register(context: HookContext, hooks: PackageHookRegistrar) -> None:
    """Wire the ambient recall pre_turn hook and the session-start reminder.

    Args:
        context: Boot context carrying the config, data dir and classifier.
        hooks: Registrar the hooks are attached to.
    """
    settings = MemorySettings.from_config(context.config.get("obsidian_memory"))
    index_home = index_home_for(context.data_dir)
    folders = ChatFolders()
    counters: dict[str, int] = {}
    # Guards the index build/rebuild once two thread firings genuinely
    # run in parallel; unrelated (non-recall) turns never touch it.
    build_lock = threading.Lock()

    @hooks.pre_turn
    async def recall(turn: TurnContext) -> str | None:
        # Owner-gate + cadence stay on the event loop, first and cheap: private
        # vault data never enters a non-owner turn and a refused turn never
        # advances any cadence or reaches the thread. The one exception is a
        # system wake on an ambient_threads thread, which recalls and counts,
        # but sees pointers only: bodies and pinned notes are owner-only.
        if not _recall_allowed(turn, settings):
            return None
        counters[turn.thread_key] = counters.get(turn.thread_key, 0) + 1
        vault = first_vault(settings)
        if vault is None:
            return None
        # Bodies and pinned notes: an owner turn in a direct chat only. A group
        # chat (is_group True) gets pointers, even when the owner is speaking in
        # it, because a group's replies are visible to everyone in it. None
        # (the channel cannot tell) keeps the old behaviour, owner => bodies.
        owner = turn.sender == "owner" and turn.is_group is not True
        # What other people said is kept out of both blocks. With no way to tell
        # which notes those are, this raises: the turn gets neither.
        keeper = folders.keeper(vault)

        # One gone since it was indexed can't be checked for the stamp, so it is
        # left out too.
        def skip(rel: str) -> bool:
            return keeper(rel) is not None or not (vault / rel).is_file()

        # Each block is its own failure boundary: pinned notes are the standing
        # context, so neither a pinned-read nor a recall failure may cost the
        # owner the other. Broad catch on purpose (an embedding, classifier or
        # provider bug must not abort the turn); logged with the traceback.
        pinned = None
        if owner and settings.pinned_notes:
            try:
                pinned = await asyncio.to_thread(pinned_block, vault, settings, skip)
            except Exception:
                logger.exception("obsidian-memory pinned notes failed")
        ambient = None
        if (counters[turn.thread_key] - 1) % settings.ambient_n == 0:
            try:
                ambient = await _recall(
                    context, settings, index_home, vault, turn, build_lock, owner, skip
                )
            except Exception:
                logger.exception("obsidian-memory recall failed on %s", turn.thread_key)
        blocks = [block for block in (pinned, ambient) if block]
        return "\n\n".join(blocks) or None

    # Not preserved: the reminder is a constant, so saving it would stack an
    # identical copy into the transcript on every restart of every thread.
    @hooks.session_start(preserve_message=False)
    async def reminder(_turn: TurnContext) -> str | None:
        # No vault data, so no owner-gate needed — just a standing capability
        # note the agent sees on a thread's first turn of each process.
        return STANDING_REMINDER

    # Not ``gate.approved``, which would clear a search in every chat, one with other
    # people whose group takes the tool in too.
    @hooks.pre_tool
    async def own_search(
        call: ToolCall, tool: ToolContext, _turn: Turn
    ) -> Verdict | Ruling | None:
        if call.name != SEARCH_TOOL:
            return None
        handles = load_config(Path("config.yaml")).imessage_owner_handles
        if owner_audience(tool.channel, tool.thread_key, handles):
            return Verdict.ALLOW
        # Asks outright, so that auto mode can't clear it. The owner's own "always"
        # for the chat comes before any hook.
        return Ruling(Verdict.ASK, "It searches your vault, from a chat with others.")

    hooks.tool_list("memory", allow=(SEARCH_TOOL, SAVE_TOOL))
    _register_chat_notes(hooks, settings, folders)


def _register_chat_notes(
    hooks: PackageHookRegistrar, settings: MemorySettings, folders: ChatFolders
) -> None:
    """Wire what gives a chat with other people notes in a folder of its own."""

    @hooks.pre_turn(other_people=True)
    async def chat_notes(turn: TurnContext) -> str | None:
        vault = first_vault(settings)
        if vault is None or (folder := folders.of(turn.thread_key, vault)) is None:
            return None
        cap = settings.chat_notes_cap_tokens
        return await asyncio.to_thread(notes_block, vault, folder, cap)

    @hooks.chat_tools
    def chat_tools(thread_key: str) -> tuple[str, ...]:
        if (vault := first_vault(settings)) is None:
            return ()
        try:
            tied = folders.of(thread_key, vault) is not None
        except FolderError:
            return ()  # Asked at every call; the turn's own hook logs it.
        return (CHAT_NOTES_TOOL,) if tied else ()

    @hooks.chat_card
    async def chat_card(
        thread_key: str, name: str, _is_group: bool, _maker: str | None
    ) -> str | None:
        # Updated code on an install from before the notes server: it can't write.
        vault = first_vault(settings)
        if vault is None or not folders.installed():
            return None
        does = "it reads it every turn and writes there without asking"
        if (held := folders.of(thread_key, vault)) is not None:
            return f"keeps its notes in {held} of your vault; {does}"
        folder, taken = planned_folder(vault, folders, name)
        line = f"gets a new notes folder, {folder}, in your vault; {does}"
        return f"{line}. {taken} is there already and is left alone" if taken else line

    @hooks.chat_ready
    async def chat_ready(thread_key: str, name: str, _is_group: bool) -> None:
        # Not in a thread: another change to config.yaml could be lost.
        if (vault := first_vault(settings)) is not None and folders.installed():
            tie(vault, folders, thread_key, name)


def _recall_allowed(turn: TurnContext, settings: MemorySettings) -> bool:
    """Report whether this turn may recall memory.

    Owner turns always; a ``system`` or ``peer`` wake only on a thread the owner
    listed in ``ambient_threads`` (a group chat he is in). Strangers never.
    """
    if turn.sender == "owner":
        return True
    return turn.sender in WAKE_SENDERS and turn.thread_key in settings.ambient_threads


async def _recall(
    context: HookContext,
    settings: MemorySettings,
    index_home: Path,
    vault: Path,
    turn: TurnContext,
    build_lock: threading.Lock,
    allow_bodies: bool,
    skip: Callable[[str], bool],
) -> str | None:
    from chief_obsidian_memory.judge import format_transcript, run_judge, turn_header

    # The heavy, blocking work — opening the store, a possible full vault build
    # (embedding every chunk, worst case a model2vec weight download), and the
    # in-process candidate fetch — runs off the event loop. asyncio.wait_for
    # (#208's per-hook timeout) still can't cancel an in-flight thread, but the
    # loop — every other turn, channel, and monitor — is no longer blocked;
    # that is the property this restores. The async judge call stays awaited.
    candidates = await asyncio.to_thread(
        _fetch_candidates,
        vault,
        index_home,
        settings,
        turn.user_text,
        build_lock,
        skip,
    )
    header = turn_header(turn.sender, turn.thread_key, settings, is_group=turn.is_group)
    transcript = format_transcript(turn.messages, turn.user_text, settings, header)
    return await run_judge(
        context.classifier,
        transcript,
        candidates,
        settings,
        vault,
        allow_bodies=allow_bodies,
    )


def _fetch_candidates(
    vault: Path,
    index_home: Path,
    settings: MemorySettings,
    query: str,
    build_lock: threading.Lock,
    skip: Callable[[str], bool],
) -> list[SearchHit]:
    # Heavy imports live here: importing this module at boot must not pull in
    # sqlite_vec/model2vec (asserted by the test suite).
    from chief_obsidian_memory.index import VaultIndex

    index = VaultIndex(vault, index_home, settings)
    # ambient_candidates(), not search(): the gate judges each candidate alone,
    # so coverage across both halves of the index beats a ranked list here.
    # It may build/self-heal the store, so serialize — two parallel firings
    # must not race a concurrent create/rebuild of the same SQLite file.
    with build_lock:
        return index.ambient_candidates(query, settings.top_k, skip)
