"""Per-thread files under ``data/sessions/<thread>/``.

styleguide: file-length — one cohesive per-thread file store.

``Settings.yaml`` holds the thread's settings, cached until the file's mtime or
size changes, so a write never reverts a hand edit; one over
``SETTINGS_MAX_CHARS`` is ignored whole.
``Instructions.md`` holds the session's own instructions and is read fresh on
every turn, capped at ``SESSION_INSTRUCTIONS_MAX_CHARS``.

Keys (``KNOWN_KEYS``): ``model`` (a model override), ``effort`` (the ``/effort``
level), ``mcp`` (``shown`` and ``hidden`` glob lists, read when the session is
created, so a hand edit applies after a restart), ``pinned`` (``true`` keeps
the chat at the top of the web sidebar; display only) and ``allow`` / ``ask``
(gate rules for this chat only: ``allow`` clears a call here without a card,
``ask`` cards it here even when the lists approve it) and ``auto`` (the
chat's own auto-mode setting, true or false; absent means it follows the global
switch) and ``tools`` (which tools the chat is offered; see
``chief.agent.tool_sets``). The thread key is
percent-encoded into the directory name so no key can name a path outside the
root; capitals are escaped as well so keys that differ only by case stay
distinct on a case-insensitive disk. A bad file never breaks a thread: it is
ignored or cut, and the owner is told once (``take_problem``). A symlinked thread
folder is never followed either: its files are ignored the same way, and removal
and the orphan sweep unlink the link rather than delete through it.
"""

import logging
import re
import shutil
import urllib.parse
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Final, Literal, TypeGuard

import yaml

from chief.config_history import write_private
from chief.tools.nofollow import is_link_refusal, read_no_link

logger = logging.getLogger(__name__)

SESSIONS_DIR = Path("data/sessions")
SETTINGS_FILE = "Settings.yaml"
INSTRUCTIONS_FILE = "Instructions.md"
# The most of a session's Instructions.md that reaches the prompt.
SESSION_INSTRUCTIONS_MAX_CHARS = 8000
# A longer Settings.yaml is ignored whole: YAML cut short is not YAML.
SETTINGS_MAX_CHARS = 8000
# _invalid says what each may hold; _load ignores any other value.
KNOWN_KEYS = frozenset(
    {"model", "effort", "mcp", "pinned", "allow", "ask", "auto", "tools"}
)
MCP_LISTS = ("shown", "hidden")
_MCP_REASON = "'mcp' must map shown/hidden to lists of glob strings"
_TOOLS_REASON = "'tools' must map set to a name, on to tool names, off to {tool: who}"
# What tools() returns for a bad block: only the reporting tools stay open.
LOCKED_TOOLS: Final[dict[str, object]] = {"locked": True}
# The gate's per-chat rule lists; each holds rule strings, as the config's lists do.
RuleList = Literal["allow", "ask"]
RULE_LISTS = frozenset({"allow", "ask"})
# Keys written only through their own method (add_rule, set_auto, set_tools_off),
# which check what they write; set() refuses them.
OWN_WRITER_KEYS = frozenset({*RULE_LISTS, "auto", "tools"})
# The sender label for the owner; a tool holder may not be named this.
OWNER_HOLDER = "owner"
_LOCKED_NOTE = "'tools' is locked to reporting tools until the file is fixed"
# A line that starts a tools block; checked on the raw text, which may not parse.
_TOOLS_LINE = re.compile(r"^tools:", re.MULTILINE)

# A file's (mtime_ns, size), or None when it is absent.
_Stamp = tuple[int, int] | None

# A percent escape (always upper-case hex) or a bare ASCII capital.
_ESCAPE_OR_CAPITAL = re.compile(r"%[0-9A-F]{2}|[A-Z]")
# The longest file name common disks allow, in bytes.
_MAX_FOLDER_NAME = 255
_LINKED = "is a symlink, which is never followed"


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
        The thread's directory (not created). A symlink there is returned as it
        is; callers never read or write through it.

    Raises:
        ValueError: The key encodes to an empty name, which is the root itself.
    """
    root = SESSIONS_DIR if root is None else root
    name = _dir_name(thread_key)
    if name.startswith("."):
        name = "%2E" + name[1:]
    if not name:
        raise ValueError(f"thread key {thread_key!r} escapes {root}")
    return root / name


def tidy_key(thread_key: str) -> str:
    """Trim a new thread's key and collapse its runs of whitespace.

    A key already stored is used as it is, spaces and all.

    Args:
        thread_key: The key as asked for.

    Returns:
        The key to store; empty when it was blank.
    """
    return " ".join(thread_key.split())


def nameable(thread_key: str) -> bool:
    """Tell whether a thread's folder name fits on disk, so its turns can run.

    Args:
        thread_key: The thread's key.
    """
    return len(session_dir(thread_key).name) <= _MAX_FOLDER_NAME


class SessionFiles:
    """Reads and writes each thread's files; see the module docstring."""

    def __init__(self, root: Path | None = None) -> None:
        """Create the store.

        Args:
            root: Sessions directory; defaults to ``SESSIONS_DIR`` at use time.
        """
        self._root = root
        # Each thread's settings and the file's (mtime, size) when they were read.
        self._cache: dict[str, tuple[_Stamp, dict[str, object]]] = {}
        # Pending owner notices, one string per thread; several are joined.
        self._problems: dict[str, str] = {}
        # Threads whose Instructions.md notice is out until the file reads clean.
        self._instr_told: set[str] = set()

    def model(self, thread_key: str) -> str | None:
        """Return the thread's model override, or None."""
        return self._string(thread_key, "model")

    def effort(self, thread_key: str) -> str | None:
        """Return the thread's ``/effort`` level, or None for the model's default."""
        return self._string(thread_key, "effort")

    def pinned(self, thread_key: str) -> bool:
        """Tell whether the thread is pinned in the web sidebar."""
        return self._settings(thread_key).get("pinned") is True

    def auto(self, thread_key: str) -> bool | None:
        """Return the chat's auto-mode setting, or None to follow the global one."""
        value = self._settings(thread_key).get("auto")
        return value if isinstance(value, bool) else None

    def set_auto(self, thread_key: str, value: bool | None) -> None:
        """Set the chat's auto-mode setting (None clears it) and persist it.

        Args:
            thread_key: The chat.
            value: True or False, or None to follow the global switch again.

        Raises:
            OSError: The write failed; the owner is told once as well.
        """
        try:
            self._store(thread_key, "auto", value)
        except OSError as error:
            self._add_problem(
                thread_key, f"auto mode could not be saved for this chat: {error}"
            )
            raise

    def with_auto(self) -> list[str]:
        """List the chats whose file holds an auto-mode setting of their own."""
        root = SESSIONS_DIR if self._root is None else self._root
        if root.is_symlink() or not root.is_dir():
            return []
        keys = [
            urllib.parse.unquote(entry.name)
            for entry in sorted(root.iterdir())
            if entry.is_dir() and not entry.is_symlink()
        ]
        return [key for key in keys if self.auto(key) is not None]

    def mcp(
        self, thread_key: str, which: Literal["shown", "hidden"]
    ) -> tuple[str, ...]:
        """Return one of the thread's MCP glob lists, or () when unset."""
        block = self._settings(thread_key).get("mcp")
        if not isinstance(block, dict):
            return ()
        return tuple(block.get(which, ()))

    def rules(self, thread_key: str, which: RuleList) -> tuple[str, ...]:
        """Return one of the chat's gate rule lists, or () when unset."""
        value = self._settings(thread_key).get(which)
        return tuple(value) if isinstance(value, list) else ()

    def add_rule(self, thread_key: str, which: RuleList, rule: str) -> None:
        """Add a rule to one of the chat's gate lists and persist it; once only.

        Args:
            thread_key: The chat.
            which: ``"allow"`` or ``"ask"``.
            rule: The rule, in the gate's own form (a tool name, ``shell: <part>``
                or ``<tool>(<scope>)``).

        Raises:
            OSError: The write failed; the old file and the cache are kept.
        """
        current = self.rules(thread_key, which)
        if rule not in current:
            self._store(thread_key, which, [*current, rule])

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

    def tools(self, thread_key: str) -> dict[str, object] | None:
        """Return the chat's ``tools`` block, None when unset, LOCKED_TOOLS when bad.

        Args:
            thread_key: The chat.
        """
        value = self._settings(thread_key).get("tools")
        if value is None:
            return None
        return value if _valid_tools(value) else LOCKED_TOOLS

    def set_tools_off(self, thread_key: str, off: Mapping[str, str]) -> None:
        """Set which tools are taken from the chat and who took each; {} clears it.

        Args:
            thread_key: The chat.
            off: Tool name to the session that took it.

        Raises:
            ValueError: The chat's ``tools`` block is bad; it is fixed by hand first.
            OSError: The write failed; the old file and the cache are kept.
        """
        current = self.tools(thread_key)
        if current is LOCKED_TOOLS:
            raise ValueError("this chat's 'tools' setting is invalid; fix it first")
        if OWNER_HOLDER in off.values():
            raise ValueError(f"{OWNER_HOLDER!r} is not a session; it can't take a tool")
        block = dict(current or {})
        if off:
            block["off"] = dict(off)
        else:
            block.pop("off", None)
        self._store(thread_key, "tools", block or None)

    def set(self, thread_key: str, key: str, value: object | None) -> None:
        """Set a key (None clears it) and persist atomically.

        Args:
            thread_key: The thread.
            key: A name in ``KNOWN_KEYS`` other than a rule list.
            value: The new value, or None to remove the key.

        Raises:
            ValueError: ``key`` is not a known setting, or a rule list (those change
                only through ``add_rule``).
            OSError: The file or its folder is a symlink, which is never written
                through, or the write failed; the old file and the cache are kept.
        """
        if key not in KNOWN_KEYS or key in OWN_WRITER_KEYS:
            raise ValueError(f"unknown setting {key!r}")
        self._store(thread_key, key, value)

    def _store(self, thread_key: str, key: str, value: object | None) -> None:
        """Write one key of the thread's file; see ``set``."""
        folder = session_dir(thread_key, self._root)
        path = folder / SETTINGS_FILE
        settings = dict(self._settings(thread_key))
        if folder.is_symlink() or path.is_symlink():
            raise OSError(f"{path} is behind a symlink; not written")
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
        if settings or path.exists():
            text = yaml.safe_dump(settings, sort_keys=True)
            if len(text) > SETTINGS_MAX_CHARS:
                # _load would ignore this file whole, dropping every setting in it.
                raise OSError(f"{path} would be over {SETTINGS_MAX_CHARS} chars")
            # A link planted after the check is replaced, its target untouched.
            write_private(path, text.encode(), 0o600, follow_link=False)
        self._cache[thread_key] = (_stamp(path), settings)

    def take_problem(self, thread_key: str) -> str | None:
        """Return the thread's pending file problems once, then None."""
        self._settings(thread_key)
        return self._problems.pop(thread_key, None)

    def instructions_path(self, thread_key: str) -> Path:
        """Return where the thread's ``Instructions.md`` lives; it may not exist."""
        return session_dir(thread_key, self._root) / INSTRUCTIONS_FILE

    def seed_instructions(self, thread_key: str, text: str) -> bool:
        """Write a new thread's ``Instructions.md`` unless the file already exists.

        The file is opened with mode ``"x"``, so an existing file is never
        overwritten and there is no check-then-write race. Called only when the
        thread's row is new, so a file the owner deleted is not brought back.

        Args:
            thread_key: The thread to seed.
            text: The file's full text, written as UTF-8.

        Returns:
            True when the file was written; False when it already existed or
            could not be written, which is logged.
        """
        path = self.instructions_path(thread_key)
        if path.parent.is_symlink():
            logger.warning("%s is a symlink; not seeding", path.parent)
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # FileExistsError here means a file sits where the directory goes,
            # which is a failure, not "already seeded".
            logger.warning(
                "could not create %s; not seeding", path.parent, exc_info=True
            )
            return False
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(text)
        except FileExistsError:
            return False
        except OSError:
            logger.warning("could not seed %s", path, exc_info=True)
            return False
        return True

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
        if path.parent.is_symlink():
            return "", f"{path.parent}: {_LINKED} — ignored"
        try:
            text = read_no_link(path).decode("utf-8").strip()
        except FileNotFoundError:
            return "", None
        except (OSError, UnicodeDecodeError) as error:
            return "", f"{path}: {_unreadable(error)} — ignored"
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
        folder = session_dir(thread_key, self._root)
        if folder.is_symlink():
            # Only the link goes: its target is not this thread's to delete.
            try:
                folder.unlink()
            except OSError:
                logger.warning("could not unlink %s", folder, exc_info=True)
        else:
            shutil.rmtree(folder, ignore_errors=True)
        self._cache.pop(thread_key, None)
        self._problems.pop(thread_key, None)
        self._instr_told.discard(thread_key)

    def _add_problem(self, thread_key: str, text: str) -> None:
        """Queue an owner notice, after any not yet taken, so none is lost."""
        logger.warning(text)
        pending = self._problems.get(thread_key)
        self._problems[thread_key] = f"{pending}\n{text}" if pending else text

    def _string(self, thread_key: str, key: str) -> str | None:
        value = self._settings(thread_key).get(key)
        return value if isinstance(value, str) else None

    def _settings(self, thread_key: str) -> dict[str, object]:
        """Return the cached settings, reloaded when the file changed on disk."""
        folder = session_dir(thread_key, self._root)
        # A linked folder is not followed, so its own (link) stamp is the one kept.
        stamp = _stamp(folder if folder.is_symlink() else folder / SETTINGS_FILE)
        cached = self._cache.get(thread_key)
        if cached is None or cached[0] != stamp:
            cached = (stamp, self._load(thread_key))
            self._cache[thread_key] = cached
        return cached[1]

    def _load(self, thread_key: str) -> dict[str, object]:
        folder = session_dir(thread_key, self._root)
        path = folder / SETTINGS_FILE
        if folder.is_symlink():
            self._add_problem(
                thread_key, f"{folder}: {_LINKED} — ignored, defaults apply"
            )
            return {}
        try:
            data = read_no_link(path).decode("utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as error:
            # Unknown whether it holds a tools block, so the limit holds.
            return self._unusable(thread_key, path, [_unreadable(error)], True)
        holds_tools = _TOOLS_LINE.search(data) is not None
        if len(data) > SETTINGS_MAX_CHARS:
            cap = f"over the {SETTINGS_MAX_CHARS}-char cap"
            return self._unusable(thread_key, path, [cap], holds_tools)
        try:
            raw = yaml.safe_load(data)
        except yaml.YAMLError:
            return self._unusable(thread_key, path, ["not valid YAML"], holds_tools)
        if raw is not None and not isinstance(raw, dict):
            return self._unusable(thread_key, path, ["not a mapping"], holds_tools)
        reasons: list[str] = []
        loaded: dict[str, object] = {}
        for key, value in (raw or {}).items():
            if key == "tools":
                value = _tools_names(value)
            if key not in KNOWN_KEYS:
                reasons.append(f"unknown key {key!r}")
            elif reason := _invalid(key, value):
                reasons.append(reason)
                if key == "tools":
                    # Kept, so a write of another key does not clear the lock.
                    loaded[key] = value
            else:
                loaded[key] = value
        if reasons:
            self._add_problem(
                thread_key, f"{path}: {'; '.join(reasons)} — ignored, defaults apply"
            )
        return loaded

    def _unusable(
        self, thread_key: str, path: Path, reasons: list[str], holds_tools: bool
    ) -> dict[str, object]:
        """Ignore a whole settings file, locking tools when it may hold a block.

        Args:
            thread_key: The chat.
            path: The settings file.
            reasons: Why the file cannot be used.
            holds_tools: Whether the raw text has a ``tools:`` line, or the file
                could not be read to tell.

        Returns:
            The settings to use: none, or only the tools lock.
        """
        if not holds_tools:
            self._add_problem(
                thread_key, f"{path}: {'; '.join(reasons)} — ignored, defaults apply"
            )
            return {}
        self._add_problem(
            thread_key,
            f"{path}: {'; '.join([*reasons, _LOCKED_NOTE])} — other settings ignored",
        )
        return {"tools": LOCKED_TOOLS}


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
        linked = entry.is_symlink()
        if not linked and not entry.is_dir():
            continue
        if urllib.parse.unquote(entry.name) in live:
            continue
        try:
            # An orphaned link is unlinked, never followed.
            entry.unlink() if linked else shutil.rmtree(entry)
        except OSError:
            # Left for the next boot's sweep to retry.
            logger.warning(
                "could not remove orphan session dir %s", entry, exc_info=True
            )
            continue
        removed.append(entry)
        logger.info("removed orphan session dir %s", entry)
    return removed


def _stamp(path: Path) -> _Stamp:
    """Return the file's (mtime, size), or None when there is none to read."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _unreadable(error: OSError | UnicodeDecodeError) -> str:
    """Say why a thread file could not be read, naming a refused symlink."""
    if isinstance(error, OSError) and is_link_refusal(error):
        return _LINKED
    return f"could not be read ({type(error).__name__})"


def _invalid(key: str, value: object) -> str | None:
    """Say why a known key's value is unusable, or None when it is fine."""
    if key == "tools":
        return None if _valid_tools(value) else _TOOLS_REASON
    if key == "mcp":
        return None if _valid_mcp(value) else _MCP_REASON
    if key in ("pinned", "auto"):
        return None if isinstance(value, bool) else f"{key!r} must be true or false"
    if key in ("allow", "ask"):
        valid = isinstance(value, list) and all(
            isinstance(rule, str) and rule for rule in value
        )
        return None if valid else f"{key!r} must be a list of rule strings"
    if isinstance(value, str) and value:
        return None
    return f"{key!r} must be a non-empty string"


_BOOL_KEY_NAMES: Final = {True: "on", False: "off"}


def _tools_names(value: object) -> object:
    """Read hand-typed ``on:``/``off:`` keys as names; YAML 1.1 makes them booleans."""
    if not isinstance(value, dict):
        return value
    return {
        (_BOOL_KEY_NAMES[key] if isinstance(key, bool) else key): item
        for key, item in value.items()
    }


def _valid_tools(value: object) -> TypeGuard[dict[str, object]]:
    """Whether ``value`` maps only set, on and off, each to its shape."""
    if not isinstance(value, dict) or not set(value) <= {"set", "on", "off"}:
        return False
    if "set" in value and not _text(value["set"]):
        return False
    on, off = value.get("on", []), value.get("off", {})
    if not isinstance(on, list) or not all(_text(name) for name in on):
        return False
    return isinstance(off, dict) and all(
        _text(k) and _text(v) and v != OWNER_HOLDER for k, v in off.items()
    )


def _text(value: object) -> bool:
    """Whether ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def _valid_mcp(value: object) -> bool:
    """Whether ``value`` maps only shown/hidden to lists of non-empty strings."""
    return isinstance(value, dict) and all(
        key in MCP_LISTS
        and isinstance(globs, list)
        and all(isinstance(glob, str) and glob for glob in globs)
        for key, globs in value.items()
    )
