"""Typed settings for the obsidian-memory package.

Read from the ``obsidian_memory`` config key the manifest declares: the loader
slices that one top-level key and hands its nested mapping to the hook, which
builds a :class:`MemorySettings` — every sub-key optional, code fills defaults.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from chief.config import load_config
from chief.persistence.state_dir import package_state_root
from chief.tools.shell.sandbox import SANDBOXED_ENV

_DEFAULT_EXCLUDE = (".obsidian/", "templates/", "attachments/", "*.bak", "*.bak.*")
_TUPLE_KEYS = (
    "include",
    "exclude",
    "vault_paths",
    "writable_paths",
    "ambient_threads",
    "pinned_notes",
)
# ``TurnContext.sender`` of a turn nobody typed: a monitor or cron wake, or a
# message from another of the owner's sessions.
WAKE_SENDERS = ("system", "peer")
_PACKAGE_NAME = "obsidian-memory"
_DATA_ROOT = Path("data/hooks")


def private_data_dir(root: Path) -> Path:
    """Locate the folder holding the index, for the CLI and the servers.

    It is the ``private_dir`` the hook is given. A sandboxed shell can't reach
    that one, so a run there keeps an index of its own in the data dir.

    Args:
        root: The instance dir.

    Returns:
        The folder; it may not exist yet.
    """
    if os.environ.get(SANDBOXED_ENV):
        return root / _DATA_ROOT / _PACKAGE_NAME
    db_path = load_config(root / "config.yaml").db_path
    return root / package_state_root(db_path) / _PACKAGE_NAME


def index_home_for(data_dir: Path) -> Path:
    """Derive the index home, the directory holding the SQLite store.

    The single derivation the ambient hook and the CLI share, so both open the
    same store.

    Args:
        data_dir: The package's data dir.

    Returns:
        The index home.
    """
    return data_dir / "index"


@dataclass(frozen=True)
class MemorySettings:
    """How the package indexes and recalls: cadence, scope, and the models.

    ``ambient_n`` — the ambient recall hook fires every Nth allowed turn (pinned
    notes ignore this cadence).
    ``window`` — transcript messages the relevance gate sees. ``top_k`` —
    candidates pre-fetched per query, and so also the number of gate calls per
    firing; small on purpose because each candidate costs one classifier call.
    Four rather than two because retrieval is hybrid — the hook's
    ``ambient_candidates`` reserves half its slots for literal matches, so four
    is the smallest split giving each half more than one candidate.
    ``injection_cap_tokens`` — ceiling on the whole tiered recall block
    (excerpts and pointers; pinned notes have their own cap).
    ``include``/``exclude`` — vault-relative path prefixes gating what indexes;
    an ``exclude`` entry with ``*``, ``?`` or ``[`` is a glob matched against the
    whole path and the file name (the defaults ``*.bak`` and ``*.bak.*`` skip
    backup files).
    ``vault_paths`` — the vault roots: the hook reads the first that exists, and
    the CLI uses the first entry. ``writable_paths`` — where the agent
    may save notes (capability follows config; empty means read-only).

    ``ambient_threads`` — thread_keys (e.g. a group chat the owner is in) where
    ambient recall also fires on ``system`` wakes, i.e. monitor wakes carrying
    other members' messages. Opt-in per thread, owner-granted: the session sees
    pointers (never excerpts or pinned notes) into the private vault there.
    Empty (the default) keeps recall owner-turn-only everywhere.

    ``auto_refresh`` — whether every ``search`` first runs the cheap mtime-gated
    sweep that keeps the index current (new/changed/deleted notes), so recall
    never needs a manual reindex; set ``false`` to fall back to manual-reindex
    mode. ``refresh_min_interval_s`` — throttle for that sweep: it is skipped
    when one ran within this many seconds (a per-vault stamp under the index
    home). Defaults to 60s so a burst of searches over a large vault does not
    re-scan on every one; set ``0`` to sweep on literally every search.

    Recall is tiered by the gate's 0-1 score: ``>= inject_threshold`` injects a
    capped excerpt (``excerpt_tokens``) of the matched chunk, ``>=
    pointer_threshold`` emits a ``path :: heading`` pointer, below drops it.
    ``injection_cap_tokens`` stays the backstop over the whole block. The gate's
    payload is bounded by ``window`` (messages, at most 50 even for ``0``);
    per-message and candidate-text caps are fixed in ``judge``. Excerpts, and
    pinned notes, reach owner turns only: on an ``ambient_threads`` wake the
    strong tier degrades to pointers and nothing is pinned. Excerpts also need
    the ``memory-relevance`` definition to declare ``scores``.

    ``pinned_notes`` — vault-relative paths whose content is injected, capped at
    ``pinned_cap_tokens``, on every owner turn, ahead of the recall block and
    regardless of ``ambient_n``. A missing file is skipped.

    ``chat_notes_cap_tokens`` — the cap on the notes a chat with other people gets
    from its own folder every turn. Which folder is whose (``chat_folders``) is read
    live instead, by ``folders``.

    The gate's model is not configured here: ``memory-relevance`` is a classifier
    like any other, and ``classifiers.memory-relevance.model`` gives it its own.
    """

    ambient_n: int = 5
    window: int = 10
    top_k: int = 4
    injection_cap_tokens: int = 1500
    embed_model: str = "minishlab/potion-base-8M"
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = _DEFAULT_EXCLUDE
    vault_paths: tuple[str, ...] = ()
    writable_paths: tuple[str, ...] = ()
    ambient_threads: tuple[str, ...] = ()
    auto_refresh: bool = True
    refresh_min_interval_s: float = 60.0
    inject_threshold: float = 0.8
    pointer_threshold: float = 0.5
    excerpt_tokens: int = 250
    pinned_notes: tuple[str, ...] = ()
    pinned_cap_tokens: int = 800
    chat_notes_cap_tokens: int = 2000

    @classmethod
    def from_config(cls, mapping: Mapping[str, Any] | None) -> "MemorySettings":
        """Build settings from the sliced ``obsidian_memory`` dict.

        Missing sub-keys take their defaults, list-valued keys become tuples, and
        unknown keys are ignored.

        Args:
            mapping: The config sub-mapping, or None for all defaults.

        Returns:
            The settings.

        Raises:
            ValueError: If ``ambient_n`` is below 1 (it is a modulus).
        """
        raw = dict(mapping or {})
        known = {f.name for f in fields(cls)}
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key not in known:
                continue
            kwargs[key] = tuple(value) if key in _TUPLE_KEYS else value
        settings = cls(**kwargs)
        if settings.ambient_n < 1:
            raise ValueError(
                f"obsidian_memory.ambient_n must be >= 1, got {settings.ambient_n}"
            )
        return settings


def first_vault(settings: MemorySettings) -> Path | None:
    """Return the first configured vault path that exists, or None.

    Args:
        settings: Supplies ``vault_paths``.
    """
    return next(
        (path for p in settings.vault_paths if (path := Path(p)).is_dir()), None
    )
