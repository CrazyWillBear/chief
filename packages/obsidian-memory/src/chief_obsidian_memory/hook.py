"""The obsidian-memory agent-loop hooks: ambient recall + a standing reminder.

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
in the folder of a chat with other people (``folders``) is never recalled or pinned.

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

from chief_obsidian_memory.config import (
    WAKE_SENDERS,
    MemorySettings,
    first_vault,
    index_home_for,
)
from chief_obsidian_memory.folders import ChatFolders
from chief_obsidian_memory.pinned import pinned_block

if TYPE_CHECKING:
    from chief.hooks import HookContext, PackageHookRegistrar, TurnContext
    from chief_obsidian_memory.retrieval import SearchHit

logger = logging.getLogger(__name__)

STANDING_REMINDER = (
    "You keep an Obsidian memory vault. To recall, call the `shell` tool with "
    '`uv run --project "$CHIEF_CODE" chief-memory search "<query>"` — it is a '
    "shell command, NOT a native tool; there is no `obsidian-memory`/`memory_search` "
    "tool to call. "
    "See the obsidian-memory skill. Save durable facts the owner shares as vault "
    "notes when your writable paths allow it."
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

        def skip(rel: str) -> bool:
            return keeper(rel) is not None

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
