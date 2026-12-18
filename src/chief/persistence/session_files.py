"""Per-thread settings kept as a file: ``data/sessions/<thread>/Settings.yaml``.

Keys: ``model`` (a model override) and ``mcp`` (``shown`` and ``hidden`` glob
lists, read when the session is created, so a hand edit applies after a
restart). The thread key is percent-encoded into the directory name so no key can name a
path outside the root; capitals are escaped as well so keys that differ only by
case stay distinct on a case-insensitive disk. A bad file never breaks a
thread: it is ignored, defaults apply, and the owner is told once
(``take_problem``).
"""

import logging
import re
import shutil
import urllib.parse
from collections.abc import Collection
from pathlib import Path
from typing import Literal

import yaml

from chief.config_history import write_private

logger = logging.getLogger(__name__)

SESSIONS_DIR = Path("data/sessions")
SETTINGS_FILE = "Settings.yaml"
# Every known setting but mcp is a non-empty string; _load ignores any other value.
KNOWN_KEYS = frozenset({"model", "effort", "mcp"})
MCP_LISTS = ("shown", "hidden")
_MCP_REASON = "'mcp' must map shown/hidden to lists of glob strings"

# A percent escape (always upper-case hex) or a bare ASCII capital.
_ESCAPE_OR_CAPITAL = re.compile(r"%[0-9A-F]{2}|[A-Z]")


def _dir_name(thread_key: str) -> str:
    """Encode a key so names differ even on a case-insensitive filesystem.

    Percent-encoding leaves letters alone, so ``web:Foo`` and ``web:foo`` would
    share a folder on macOS's default disk. Capitals are escaped too (``%46``);
    escapes stay upper-case hex and every literal letter is lower-case, so two
    distinct keys never collide when case is ignored.
    """
    quoted = urllib.parse.quote(thread_key, safe="")
    return _ESCAPE_OR_CAPITAL.sub(
        lambda m: m.group() if m.group().startswith("%") else f"%{ord(m.group()):02X}",
        quoted,
    )


def session_dir(thread_key: str, root: Path | None = None) -> Path:
    """Return the directory holding a thread's files.

    Args:
        thread_key: The thread's key; percent-encoded (capitals too) into one
            path segment.
        root: Parent directory; defaults to ``SESSIONS_DIR`` read at call time.

    Returns:
        The thread's directory (not created).

    Raises:
        ValueError: The key does not map to a direct child of the root.
    """
    root = SESSIONS_DIR if root is None else root
    name = _dir_name(thread_key)
    if name.startswith("."):
        name = "%2E" + name[1:]
    path = root / name
    if path.resolve().parent != root.resolve():
        raise ValueError(f"thread key {thread_key!r} escapes {root}")
    return path


class SessionFiles:
    """Reads and writes each thread's ``Settings.yaml``, cached per process."""

    def __init__(self, root: Path | None = None) -> None:
        """Create the store.

        Args:
            root: Sessions directory; defaults to ``SESSIONS_DIR`` at use time.
        """
        self._root = root
        self._cache: dict[str, dict[str, object]] = {}
        self._problems: dict[str, str] = {}

    def model(self, thread_key: str) -> str | None:
        """Return the thread's model override, or None."""
        return self._string(thread_key, "model")

    def effort(self, thread_key: str) -> str | None:
        """Return the thread's ``/effort`` level, or None for the model's default."""
        return self._string(thread_key, "effort")

    def mcp(
        self, thread_key: str, which: Literal["shown", "hidden"]
    ) -> tuple[str, ...]:
        """Return one of the thread's MCP glob lists, or () when unset."""
        block = self._settings(thread_key).get("mcp")
        if not isinstance(block, dict):
            return ()
        return tuple(block.get(which, ()))

    def set_mcp(
        self,
        thread_key: str,
        which: Literal["shown", "hidden"],
        globs: tuple[str, ...],
    ) -> None:
        """Set one of the thread's MCP glob lists and persist it; () clears it.

        Args:
            thread_key: The thread.
            which: ``"shown"`` (opt-in tools) or ``"hidden"``.
            globs: The new globs.

        Raises:
            OSError: The write failed; the old file and the cache are kept.
        """
        current = self._settings(thread_key).get("mcp")
        block = dict(current) if isinstance(current, dict) else {}
        if globs:
            block[which] = list(globs)
        else:
            block.pop(which, None)
        self.set(thread_key, "mcp", block or None)

    def set(self, thread_key: str, key: str, value: object | None) -> None:
        """Set a key (None clears it) and persist atomically.

        Args:
            thread_key: The thread.
            key: A name in ``KNOWN_KEYS``.
            value: The new value, or None to remove the key.

        Raises:
            ValueError: ``key`` is not a known setting.
            OSError: The write failed; the old file and the cache are kept.
        """
        if key not in KNOWN_KEYS:
            raise ValueError(f"unknown setting {key!r}")
        path = session_dir(thread_key, self._root) / SETTINGS_FILE
        settings = dict(self._settings(thread_key))
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
        if settings or path.exists():
            data = yaml.safe_dump(settings, sort_keys=True).encode()
            write_private(path, data, 0o600)
        self._cache[thread_key] = settings

    def take_problem(self, thread_key: str) -> str | None:
        """Return the thread's pending file problem once, then None."""
        self._settings(thread_key)
        return self._problems.pop(thread_key, None)

    def remove(self, thread_key: str) -> None:
        """Delete the thread's directory and forget it."""
        shutil.rmtree(session_dir(thread_key, self._root), ignore_errors=True)
        self._cache.pop(thread_key, None)
        self._problems.pop(thread_key, None)

    def _string(self, thread_key: str, key: str) -> str | None:
        value = self._settings(thread_key).get(key)
        return value if isinstance(value, str) else None

    def _settings(self, thread_key: str) -> dict[str, object]:
        if thread_key not in self._cache:
            self._cache[thread_key] = self._load(thread_key)
        return self._cache[thread_key]

    def _load(self, thread_key: str) -> dict[str, object]:
        path = session_dir(thread_key, self._root) / SETTINGS_FILE
        reasons: list[str] = []
        loaded: dict[str, object] = {}
        try:
            raw = yaml.safe_load(path.read_bytes())
        except FileNotFoundError:
            return {}
        except OSError:
            raw, reasons = None, ["unreadable"]
        except yaml.YAMLError:
            raw, reasons = None, ["not valid YAML"]
        if raw is not None and not isinstance(raw, dict):
            reasons.append("not a mapping")
        elif raw is not None:
            for key, value in raw.items():
                if key not in KNOWN_KEYS:
                    reasons.append(f"unknown key {key!r}")
                elif key == "mcp" and not _valid_mcp(value):
                    reasons.append(_MCP_REASON)
                elif key != "mcp" and not (isinstance(value, str) and value):
                    reasons.append(f"{key!r} must be a non-empty string")
                else:
                    loaded[key] = value
        if reasons:
            text = f"{path}: {'; '.join(reasons)} — ignored, defaults apply"
            self._problems[thread_key] = text
            logger.warning(text)
        return loaded


def sweep_orphans(live: Collection[str], root: Path | None = None) -> list[Path]:
    """Remove thread directories whose key has no session row.

    Args:
        live: Keys of the threads that still have a session row.
        root: Sessions directory; defaults to ``SESSIONS_DIR`` read at call time.

    Returns:
        The directories removed, in name order.
    """
    root = SESSIONS_DIR if root is None else root
    if root.is_symlink() or not root.is_dir():
        return []
    removed: list[Path] = []
    for entry in sorted(root.iterdir()):
        # is_symlink before is_dir: is_dir follows a link out of the tree.
        if entry.is_symlink() or not entry.is_dir():
            continue
        if urllib.parse.unquote(entry.name) in live:
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            # Left for the next boot's sweep to retry.
            logger.warning(
                "could not remove orphan session dir %s", entry, exc_info=True
            )
            continue
        removed.append(entry)
        logger.info("removed orphan session dir %s", entry)
    return removed


def _valid_mcp(value: object) -> bool:
    """Whether ``value`` maps only shown/hidden to lists of non-empty strings."""
    return isinstance(value, dict) and all(
        key in MCP_LISTS
        and isinstance(globs, list)
        and all(isinstance(glob, str) and glob for glob in globs)
        for key, globs in value.items()
    )
