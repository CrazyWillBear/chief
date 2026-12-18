"""Per-thread files under ``data/sessions/<thread>/``.

``Settings.yaml`` holds the thread's settings and is cached per process.
``Instructions.md`` holds the session's own instructions and is read fresh on
every turn, capped at ``SESSION_INSTRUCTIONS_MAX_CHARS``.

The thread key is percent-encoded into the directory name so no key can name a
path outside the root; capitals are escaped as well so keys that differ only by
case stay distinct on a case-insensitive disk. A bad file never breaks a
thread: it is ignored or cut, and the owner is told once (``take_problem``).
"""

import logging
import re
import shutil
import urllib.parse
from pathlib import Path

import yaml

from chief.config_history import write_private

logger = logging.getLogger(__name__)

SESSIONS_DIR = Path("data/sessions")
SETTINGS_FILE = "Settings.yaml"
INSTRUCTIONS_FILE = "Instructions.md"
# The most of a session's Instructions.md that reaches the prompt.
SESSION_INSTRUCTIONS_MAX_CHARS = 8000
KNOWN_KEYS = frozenset({"model"})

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
    """Reads and writes each thread's files; see the module docstring."""

    def __init__(self, root: Path | None = None) -> None:
        """Create the store.

        Args:
            root: Sessions directory; defaults to ``SESSIONS_DIR`` at use time.
        """
        self._root = root
        self._cache: dict[str, dict[str, object]] = {}
        # Pending owner notices, one string per thread; several are joined.
        self._problems: dict[str, str] = {}
        # Threads whose Instructions.md notice is out until the file reads clean.
        self._instr_told: set[str] = set()

    def model(self, thread_key: str) -> str | None:
        """Return the thread's model override, or None."""
        value = self._settings(thread_key).get("model")
        return value if isinstance(value, str) else None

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
        """Return the thread's pending file problems once, then None."""
        self._settings(thread_key)
        return self._problems.pop(thread_key, None)

    def instructions_path(self, thread_key: str) -> Path:
        """Return where the thread's ``Instructions.md`` lives; it may not exist."""
        return session_dir(thread_key, self._root) / INSTRUCTIONS_FILE

    def instructions(self, thread_key: str) -> str:
        """Return the thread's ``Instructions.md`` as it is on disk right now.

        Read on every call and never cached, so an edit shows up on the next
        turn. The text is stripped, and one over ``SESSION_INSTRUCTIONS_MAX_CHARS``
        is cut and ends with a marker line. A missing or blank file reads as
        ``""``. A file that is over the cap, unreadable, or not UTF-8 gives what
        it can and queues one owner notice; the notice is not repeated until the
        file reads clean again.

        Args:
            thread_key: The thread whose file to read.

        Returns:
            The text to put in the prompt, or ``""``.
        """
        text, problem = self._read_instructions(thread_key)
        if problem is None:
            self._instr_told.discard(thread_key)
        elif thread_key not in self._instr_told:
            self._instr_told.add(thread_key)
            self._add_problem(thread_key, problem)
        return text

    def _read_instructions(self, thread_key: str) -> tuple[str, str | None]:
        """Return the capped text and the problem to report, if the file has one."""
        path = self.instructions_path(thread_key)
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return "", None
        except (OSError, UnicodeDecodeError) as error:
            kind = type(error).__name__
            return "", f"{path}: could not be read ({kind}) — ignored"
        cap = SESSION_INSTRUCTIONS_MAX_CHARS
        if len(text) <= cap:
            return text, None
        marker = (
            f"[truncated: this file is {len(text)} chars; "
            f"only the first {cap} are shown]"
        )
        problem = f"{path}: {len(text)} chars exceeds the {cap}-char cap — truncated"
        return f"{text[:cap]}\n{marker}", problem

    def remove(self, thread_key: str) -> None:
        """Delete the thread's directory and forget it."""
        shutil.rmtree(session_dir(thread_key, self._root), ignore_errors=True)
        self._cache.pop(thread_key, None)
        self._problems.pop(thread_key, None)
        self._instr_told.discard(thread_key)

    def _add_problem(self, thread_key: str, text: str) -> None:
        """Queue an owner notice, after any not yet taken, so none is lost."""
        logger.warning(text)
        pending = self._problems.get(thread_key)
        self._problems[thread_key] = f"{pending}\n{text}" if pending else text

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
                elif key == "model" and not (isinstance(value, str) and value):
                    reasons.append("'model' must be a non-empty string")
                else:
                    loaded[key] = value
        if reasons:
            self._add_problem(
                thread_key, f"{path}: {'; '.join(reasons)} — ignored, defaults apply"
            )
        return loaded
