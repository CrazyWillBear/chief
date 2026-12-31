"""Per-thread files under ``data/sessions/<thread>/``.

styleguide: file-length — one cohesive per-thread file store.

``Settings.yaml`` holds the thread's settings, cached until the file's mtime or
size changes, so a write never reverts a hand edit; one over
``SETTINGS_MAX_CHARS`` cannot be used (see below).
``Instructions.md`` holds the session's own instructions and is read fresh on
every turn, capped at ``SESSION_INSTRUCTIONS_MAX_CHARS``. A squad's file is read
the same way, through ``SessionFiles.instructions(thread, path)``.

Keys (``KNOWN_KEYS``): ``model`` (a model override), ``effort`` (the ``/effort``
level), ``mcp`` (``shown`` and ``hidden`` glob lists, read when the session is
created, so a hand edit applies after a restart), ``pinned`` (``true`` keeps
the chat at the top of the web sidebar; display only) and ``allow`` / ``ask``
(gate rules for this chat only: ``allow`` clears a call here without a card,
``ask`` cards it here even when the lists approve it) and ``auto`` (the
chat's own auto-mode setting, true or false; absent means it follows the global
switch) and ``tools`` (which tools the chat is offered; see
``chief.agent.tool_sets``), ``permissions`` (what the chat may reach; see
``chief.permissions``) and ``autocompact`` (the chat's own compaction limit:
tokens, a whole number above 0, or a share of the model's window, a decimal up to
1.0; set by ``/autocompact``). The thread key is
percent-encoded into the directory name so no key can name a path outside the
root; capitals are escaped as well so keys that differ only by case stay
distinct on a case-insensitive disk. A settings file that cannot be used (YAML
that does not parse, over the cap, not a mapping, unreadable, or in a symlinked
folder, which is never followed) makes every call in its chat ask the owner,
turns auto mode off, and refuses writes until it is fixed. A bad single key is
kept as written and reported; ``_EFFECT`` says what it does. A write of any key
keeps the rest of the file as it is. The owner is told once (``take_problem``).
Removal and the orphan sweep unlink a symlinked folder rather than delete
through it.
"""

import logging
import re
import shutil
import urllib.parse
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Final, Literal, NamedTuple, TypeGuard

import yaml

from chief.permissions import ChatScope, Permissions, read_permissions
from chief.private_file import write_private
from chief.tools.nofollow import is_link_refusal, read_no_link

logger = logging.getLogger(__name__)

SESSIONS_DIR = Path("data/sessions")
SETTINGS_FILE = "Settings.yaml"
INSTRUCTIONS_FILE = "Instructions.md"
# The most of a session's Instructions.md that reaches the prompt.
SESSION_INSTRUCTIONS_MAX_CHARS = 8000
# A longer Settings.yaml cannot be used: YAML cut short is not YAML.
SETTINGS_MAX_CHARS = 8000
# _invalid says what each may hold; _load reports any other value.
KNOWN_KEYS = frozenset(
    {
        "model",
        "effort",
        "mcp",
        "pinned",
        "allow",
        "ask",
        "auto",
        "tools",
        "permissions",
        "autocompact",
    }
)
MCP_LISTS = ("shown", "hidden")
_MCP_REASON = "'mcp' must map shown/hidden to lists of glob strings"
_AUTOCOMPACT_REASON = (
    "'autocompact' must be a number of tokens above 0, or a share like 0.4"
)
_TOOLS_REASON = (
    "'tools' must map set to a name or names, on to tool names, off to {tool: who}"
)
# What tools() returns for a bad block: it names no usable list.
LOCKED_TOOLS: Final[dict[str, object]] = {"locked": True}
# The gate's per-chat rule lists; each holds rule strings, as the config's lists do.
RuleList = Literal["allow", "ask"]
RULE_LISTS = frozenset({"allow", "ask"})
# Keys written only through their own method (add_rule, set_auto, set_tool,
# set_tools_off, set_chats), which check what they write; set() refuses them.
OWN_WRITER_KEYS = frozenset({*RULE_LISTS, "auto", "tools", "permissions"})
# The holder of a tool the owner switched off in the settings panel; no session
# may give it back, and no session may be named this (see session action=tools).
OWNER_HOLDER = "owner"
# What a bad known key does, said to the owner; any other is ignored.
_EFFECT: Final = {
    "ask": "every call in this chat asks until it is fixed",
    "auto": "auto mode is off for this chat until it is fixed",
    "tools": "no permission group counts until the file is fixed",
    "mcp": "every MCP tool is hidden until the file is fixed",
    "permissions": "a bad entry counts as its narrowest value",
}
# Said with a file that cannot be used: its chat's calls ask, nothing is saved.
_UNUSABLE_EFFECT = (
    "every call in this chat asks the owner, auto mode is off, "
    "and nothing is saved until the file is fixed"
)

# A file's (mtime_ns, size), or None when it is absent.
_Stamp = tuple[int, int] | None


class _Loaded(NamedTuple):
    """A thread's settings as its file read: the keys, and why it cannot be used."""

    settings: dict[str, object]
    # Why the whole file cannot be used, or None; see the module docstring.
    unusable: str | None = None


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
        self._cache: dict[str, tuple[_Stamp, _Loaded]] = {}
        # Pending owner notices, one string per thread; several are joined.
        self._problems: dict[str, str] = {}
        # (thread, file) pairs whose Instructions.md notice is out until the file
        # reads clean; a squad's file is told once per thread that reads it.
        self._instr_told: set[tuple[str, Path]] = set()

    def model(self, thread_key: str) -> str | None:
        """Return the thread's model override, or None."""
        return self._string(thread_key, "model")

    def effort(self, thread_key: str) -> str | None:
        """Return the thread's ``/effort`` level, or None for the model's default."""
        return self._string(thread_key, "effort")

    def autocompact(self, thread_key: str) -> int | float | None:
        """Return the chat's own compaction limit, or None for the default.

        An int is tokens, a float a share of the model's window.
        """
        value = self._settings(thread_key).get("autocompact")
        if isinstance(value, int | float) and _invalid("autocompact", value) is None:
            return value
        return None

    def pinned(self, thread_key: str) -> bool:
        """Tell whether the thread is pinned in the web sidebar."""
        return self._settings(thread_key).get("pinned") is True

    def auto(self, thread_key: str) -> bool | None:
        """Return the chat's auto-mode setting, or None to follow the global one.

        Off when the chat's file cannot be used, or its setting is bad.
        """
        loaded = self._loaded(thread_key)
        if loaded.unusable is not None:
            return False
        if "auto" not in loaded.settings:
            return None
        return loaded.settings["auto"] is True

    def settings_path(self, thread_key: str) -> Path:
        """Return where the thread's ``Settings.yaml`` lives; it may not exist."""
        return session_dir(thread_key, self._root) / SETTINGS_FILE

    def unusable(self, thread_key: str) -> str | None:
        """Return why the chat's settings file cannot be used, or None.

        Args:
            thread_key: The chat.
        """
        return self._loaded(thread_key).unusable

    def blocked(self, thread_key: str) -> str | None:
        """Return why every call in the chat asks the owner, or None.

        That is a file that cannot be used, or an ``ask`` list that is bad.

        Args:
            thread_key: The chat.
        """
        loaded = self._loaded(thread_key)
        if loaded.unusable is not None:
            return loaded.unusable
        return _invalid("ask", loaded.settings.get("ask", []))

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
            self.add_problem(
                thread_key, f"auto mode could not be saved for this chat: {error}"
            )
            raise

    def with_auto(self) -> list[str]:
        """List the chats whose file holds an auto-mode setting of their own."""
        return [key for key in self._chats() if self.auto(key) is not None]

    def naming(self, list_name: str) -> dict[str, list[str]]:
        """Return each chat whose file names a permission group, with all it names.

        A chat whose ``tools`` block is bad names none.

        Args:
            list_name: The group's name.
        """
        found = {}
        for key in self._chats():
            chosen = (self.tools(key) or {}).get("set", [])
            names = list(chosen) if isinstance(chosen, list) else [str(chosen)]
            if list_name in names:
                found[key] = names
        return found

    def _chats(self) -> list[str]:
        """List the chats that have a folder of their own, a finished one's too."""
        root = SESSIONS_DIR if self._root is None else self._root
        if root.is_symlink() or not root.is_dir():
            return []
        return [
            urllib.parse.unquote(entry.name)
            for entry in sorted(root.iterdir())
            if entry.is_dir() and not entry.is_symlink()
        ]

    def mcp(
        self, thread_key: str, which: Literal["shown", "hidden"]
    ) -> tuple[str, ...]:
        """Return one of the thread's MCP glob lists, or () when unset.

        A bad ``mcp`` block hides every MCP tool until it is fixed: a hide list that
        cannot be read must not let any tool through.
        """
        settings = self._settings(thread_key)
        if "mcp" not in settings:
            return ()
        block = settings["mcp"]
        if not isinstance(block, dict) or not _valid_mcp(block):
            return ("*",) if which == "hidden" else ()
        return tuple(block.get(which, ()))

    def rules(self, thread_key: str, which: RuleList) -> tuple[str, ...]:
        """Return one of the chat's gate rule lists, or () when unset."""
        value = self._settings(thread_key).get(which)
        return tuple(value) if _valid_rules(value) else ()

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
        self._extendable(thread_key, which)
        current = self.rules(thread_key, which)
        if rule not in current:
            self._store(thread_key, which, [*current, rule])

    def remove_rule(self, thread_key: str, which: RuleList, rule: str) -> None:
        """Take a rule out of one of the chat's gate lists; a rule not there is no-op.

        Args:
            thread_key: The chat.
            which: ``"allow"`` or ``"ask"``.
            rule: The rule to take out, as ``add_rule`` stored it.

        Raises:
            OSError: The write failed; the old file and the cache are kept.
        """
        self._extendable(thread_key, which)
        current = self.rules(thread_key, which)
        if rule in current:
            kept = [kept_rule for kept_rule in current if kept_rule != rule]
            self._store(thread_key, which, kept or None)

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
        self._extendable(thread_key, "mcp")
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
        settings = self._settings(thread_key)
        if "tools" not in settings:
            return None
        value = settings["tools"]
        return value if _valid_tools(value) else LOCKED_TOOLS

    def set_tools_off(self, thread_key: str, off: Mapping[str, str]) -> None:
        """Set which tools are taken from the chat and who took each; {} clears it.

        Args:
            thread_key: The chat.
            off: Tool name to the session that took it.

        Raises:
            OSError: The chat's ``tools`` block is bad, or the write failed; the
                old file and the cache are kept.
        """
        self._extendable(thread_key, "tools")
        block = dict(self.tools(thread_key) or {})
        if off:
            block["off"] = dict(off)
        else:
            block.pop("off", None)
        self._store(thread_key, "tools", block or None)

    def set_tools_list(self, thread_key: str, names: list[str]) -> None:
        """Set the permission groups a chat is offered from.

        [] clears them, and the tools added on top of them.

        Args:
            thread_key: The chat.
            names: The list names; one is written as a bare name, several as a list.

        Raises:
            OSError: The chat's ``tools`` block is bad, or the write failed; the
                old file and the cache are kept.
        """
        self._extendable(thread_key, "tools")
        block = dict(self.tools(thread_key) or {})
        if names:
            block["set"] = names[0] if len(names) == 1 else list(names)
        else:
            block.pop("set", None)
            block.pop("on", None)
        self._store(thread_key, "tools", block or None)

    def permissions(self, thread_key: str) -> Permissions:
        """Return the chat's own ``permissions``, bad ones as their narrowest value.

        Args:
            thread_key: The chat.
        """
        loaded = self._loaded(thread_key)
        block = None if loaded.unusable else loaded.settings.get("permissions", {})
        return read_permissions(block)[0]

    def permissions_problem(self, thread_key: str) -> str | None:
        """Say what is bad in the chat's ``permissions``; None when nothing is.

        Args:
            thread_key: The chat.
        """
        return read_permissions(self._settings(thread_key).get("permissions", {}))[1]

    def set_chats(self, thread_key: str, chats: ChatScope | None) -> None:
        """Set whose messages the chat's shell may read; None follows its lists.

        Args:
            thread_key: The chat.
            chats: The scope, or None.

        Raises:
            OSError: The chat's ``permissions`` are bad, or the write failed; the
                old file and the cache are kept.
        """
        self._extendable(thread_key, "permissions")
        self._store(thread_key, "permissions", {"chats": chats} if chats else None)

    def limits_of(self, source: str) -> dict[str, object]:
        """Return ``source``'s limits, which a chat it makes copies from.

        These are the ``ask`` rules, the ``tools`` block, the hidden MCP globs and
        ``permissions`` narrower than the lists' (a wider one is the owner's to give);
        a key present but bad is refused, since a copy would lose it.

        Raises:
            OSError: If ``source``'s file cannot be used, or holds a bad limit.
        """
        loaded = self._loaded(source)
        path = self.settings_path(source)
        if loaded.unusable is not None:
            raise OSError(f"{source}'s settings: {loaded.unusable}; not copied")
        limits: dict[str, object] = {}
        for key in ("ask", "tools", "mcp", "permissions"):
            if key not in loaded.settings:
                continue
            value = loaded.settings[key]
            if reason := _invalid(key, value):
                raise OSError(
                    f"{source}'s settings ({path}): {reason}; not copied, "
                    "fix the file first"
                )
            if key == "mcp" and isinstance(value, dict):
                value = {"hidden": value["hidden"]} if value.get("hidden") else None
            if key == "permissions" and value != {"chats": "own"}:
                continue
            if value is not None:
                limits[key] = value
        return limits

    def set_limits(self, thread_key: str, limits: dict[str, object]) -> None:
        """Write limits, shaped as :meth:`limits_of` gives them, into a thread's file.

        Raises:
            OSError: If the file cannot be saved.
        """
        self._store_many(thread_key, limits)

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

    def set_tool(
        self,
        thread_key: str,
        tool: str,
        state: Literal["on", "ask", "off"],
        *,
        extra: bool = False,
    ) -> None:
        """Set one tool to On, Ask me each time or Off, in one write.

        Off is the owner's ``tools`` entry; Ask is the tool's bare name in ``ask``.

        Args:
            thread_key: The chat.
            tool: The tool's name.
            state: ``"on"``, ``"ask"`` or ``"off"``.
            extra: Whether "on" and "ask" add the tool on top of a list even when
                the chat names none, as a chat with other people's default list needs.

        Raises:
            OSError: The chat's ``tools`` or ``ask`` value is bad, or the write
                failed; the old file and the cache are kept.
        """
        self._extendable(thread_key, "tools")
        self._extendable(thread_key, "ask")
        block = dict(self.tools(thread_key) or {})
        holders = block.get("off")
        off = dict(holders) if isinstance(holders, dict) else {}
        off.pop(tool, None)
        asked = list(self.rules(thread_key, "ask"))
        if state == "off":
            off[tool] = OWNER_HOLDER
        if state == "ask" and tool not in asked:
            asked.append(tool)
        if state != "ask":
            asked = [rule for rule in asked if rule != tool]
        if off:
            block["off"] = off
        else:
            block.pop("off", None)
        if extra or "set" in block:
            on = block.get("on")
            extras = (
                [name for name in on if name != tool] if isinstance(on, list) else []
            )
            if state != "off":
                extras.append(tool)
            if extras:
                block["on"] = extras
            else:
                block.pop("on", None)
        self._store_many(thread_key, {"tools": block or None, "ask": asked or None})

    def _store(self, thread_key: str, key: str, value: object | None) -> None:
        """Write one key of the thread's file; see ``set``."""
        self._store_many(thread_key, {key: value})

    def _store_many(
        self, thread_key: str, changes: Mapping[str, object | None]
    ) -> None:
        """Write several keys of the thread's file in one write; see ``set``."""
        folder = session_dir(thread_key, self._root)
        path = folder / SETTINGS_FILE
        loaded = self._loaded(thread_key)
        if loaded.unusable is not None:
            raise OSError(f"{path}: {loaded.unusable}; not saved, fix the file first")
        settings = dict(loaded.settings)
        for key, value in changes.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
        if settings or path.exists():
            text = yaml.safe_dump(settings, sort_keys=True)
            if len(text) > SETTINGS_MAX_CHARS:
                # _load would refuse this file, cutting every setting in it.
                raise OSError(f"{path} would be over {SETTINGS_MAX_CHARS} chars")
            # A link planted after the check is replaced, its target untouched.
            write_private(path, text.encode(), 0o600, follow_link=False)
        self._cache[thread_key] = (_stamp(path), _Loaded(settings))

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

    def instructions(self, thread_key: str, path: Path | None = None) -> str:
        """Return an ``Instructions.md`` as it is on disk right now.

        Read on every call and never cached, so an edit shows up on the next
        turn. The text is stripped, and one over ``SESSION_INSTRUCTIONS_MAX_CHARS``
        is cut and ends with a marker line. A missing or blank file reads as
        ``""``. A file that is over the cap, unreadable, or not UTF-8 gives what
        it can and queues one owner notice; the notice is not repeated until the
        file reads clean again.

        Args:
            thread_key: The thread whose prompt reads the file; it owns the notice.
            path: The file to read; defaults to the thread's own session file.

        Returns:
            The text to put in the prompt, or ``""``.
        """
        path = self.instructions_path(thread_key) if path is None else path
        text, problem = read_instructions(path)
        cap = SESSION_INSTRUCTIONS_MAX_CHARS
        if problem is None and len(text) > cap:
            marker = (
                f"[truncated: this file is {len(text)} chars; "
                f"only the first {cap} are shown]"
            )
            problem = (
                f"{path}: {len(text)} chars exceeds the {cap}-char cap — truncated"
            )
            text = f"{text[:cap]}\n{marker}"
        key = (thread_key, path)
        if problem is None:
            self._instr_told.discard(key)
        elif key not in self._instr_told:
            self._instr_told.add(key)
            self.add_problem(thread_key, problem)
        return text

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
        self._instr_told = {key for key in self._instr_told if key[0] != thread_key}

    def add_problem(self, thread_key: str, text: str) -> None:
        """Queue an owner notice, after any not yet taken, so none is lost.

        Args:
            thread_key: The thread whose settings have the problem.
            text: What to tell the owner.
        """
        logger.warning(text)
        pending = self._problems.get(thread_key)
        self._problems[thread_key] = f"{pending}\n{text}" if pending else text

    def _string(self, thread_key: str, key: str) -> str | None:
        value = self._settings(thread_key).get(key)
        return (
            value if isinstance(value, str) and _invalid(key, value) is None else None
        )

    def _extendable(self, thread_key: str, key: str) -> None:
        """Refuse a write that extends ``key`` while its value in the file is bad.

        Extending would drop the bad value; the owner fixes it by hand first.

        Raises:
            OSError: The key is bad, and nothing is written.
        """
        settings = self._settings(thread_key)
        reason = _invalid(key, settings[key]) if key in settings else None
        if reason is not None:
            path = self.settings_path(thread_key)
            raise OSError(f"{path}: {reason}; not saved, fix the file first")

    def _settings(self, thread_key: str) -> dict[str, object]:
        """Return the thread's keys as its file last read; see ``_loaded``."""
        return self._loaded(thread_key).settings

    def _loaded(self, thread_key: str) -> _Loaded:
        """Return the cached reading, reloaded when the file changed on disk."""
        folder = session_dir(thread_key, self._root)
        # A linked folder is not followed, so its own (link) stamp is the one kept.
        stamp = _stamp(folder if folder.is_symlink() else folder / SETTINGS_FILE)
        cached = self._cache.get(thread_key)
        if cached is None or cached[0] != stamp:
            cached = (stamp, self._load(thread_key))
            self._cache[thread_key] = cached
        return cached[1]

    def _load(self, thread_key: str) -> _Loaded:
        folder = session_dir(thread_key, self._root)
        path = folder / SETTINGS_FILE
        if folder.is_symlink():
            return self._unusable(thread_key, folder, _LINKED)
        try:
            data = read_no_link(path).decode("utf-8")
        except FileNotFoundError:
            return _Loaded({})
        except (OSError, UnicodeDecodeError) as error:
            return self._unusable(thread_key, path, _unreadable(error))
        if len(data) > SETTINGS_MAX_CHARS:
            cap = f"over the {SETTINGS_MAX_CHARS}-char cap"
            return self._unusable(thread_key, path, cap)
        try:
            raw = yaml.safe_load(data)
        except (yaml.YAMLError, ValueError, RecursionError):
            # ValueError: a date YAML reads but cannot build, like 2026-13-45.
            return self._unusable(thread_key, path, "not valid YAML")
        if raw is not None and not isinstance(raw, dict):
            return self._unusable(thread_key, path, "not a mapping")
        reasons: list[str] = []
        loaded: dict[str, object] = {}
        for key, value in (raw or {}).items():
            if key == "tools":
                value = _tools_names(value)
            elif key in RULE_LISTS:
                value = _rule_texts(value)
            if key not in KNOWN_KEYS:
                reasons.append(f"unknown key {key!r} — ignored")
                continue
            # Kept even when bad, so a write of another key does not drop it.
            loaded[key] = value
            if reason := _invalid(key, value):
                reasons.append(
                    f"{reason} — {_EFFECT.get(key, 'ignored, defaults apply')}"
                )
        if reasons:
            self.add_problem(thread_key, f"{path}: {'; '.join(reasons)}")
        return _Loaded(loaded)

    def _unusable(self, thread_key: str, where: Path, reason: str) -> _Loaded:
        """Say a settings file cannot be used; its calls ask until it is fixed."""
        self.add_problem(thread_key, f"{where}: {reason} — {_UNUSABLE_EFFECT}")
        return _Loaded({}, reason)


def read_instructions(path: Path) -> tuple[str, str | None]:
    """Return an Instructions.md's whole text, stripped, and any problem with it.

    The file is opened as a session's own is: a symlinked file or folder is
    never followed. No cap is applied here; the caller decides what to keep.

    Args:
        path: The file to read; it may not exist.

    Returns:
        The stripped text (``""`` when missing, refused or unreadable) and the
        owner notice for a refused or unreadable file, else None.
    """
    if path.parent.is_symlink():
        return "", f"{path.parent}: {_LINKED} — ignored"
    try:
        return read_no_link(path).decode("utf-8").strip(), None
    except FileNotFoundError:
        return "", None
    except (OSError, UnicodeDecodeError) as error:
        return "", f"{path}: {_unreadable(error)} — ignored"


def sweep_dirs(root: Path, keep: Callable[[str], bool]) -> list[Path]:
    """Remove each directory or link in ``root`` whose name ``keep`` rejects.

    A symlink is unlinked, never followed. Nothing is done when ``root`` is
    itself a symlink or is missing.

    Args:
        root: The directory whose entries are checked.
        keep: Called with each entry's name; False removes the entry.

    Returns:
        The entries removed, in name order.
    """
    if root.is_symlink() or not root.is_dir():
        return []
    removed: list[Path] = []
    for entry in sorted(root.iterdir()):
        # is_symlink before is_dir: is_dir follows a link out of the tree.
        linked = entry.is_symlink()
        if not linked and not entry.is_dir():
            continue
        if keep(entry.name):
            continue
        try:
            # An orphaned link is unlinked, never followed.
            entry.unlink() if linked else shutil.rmtree(entry)
        except OSError:
            # Left for the next boot's sweep to retry.
            logger.warning("could not remove orphan dir %s", entry, exc_info=True)
            continue
        removed.append(entry)
        logger.info("removed orphan dir %s", entry)
    return removed


def sweep_orphans(live: Collection[str], root: Path | None = None) -> list[Path]:
    """Remove thread directories whose key has no session row.

    Args:
        live: Keys of the threads that still have a session row.
        root: Sessions directory; defaults to ``SESSIONS_DIR`` read at call time.

    Returns:
        The directories removed, in name order.
    """
    root = SESSIONS_DIR if root is None else root
    return sweep_dirs(root, lambda name: urllib.parse.unquote(name) in live)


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
    if key == "permissions":
        return read_permissions(value)[1]
    if key == "mcp":
        return None if _valid_mcp(value) else _MCP_REASON
    if key == "autocompact":
        tokens = type(value) is int and value > 0
        share = isinstance(value, float) and 0 < value <= 1
        return None if tokens or share else _AUTOCOMPACT_REASON
    if key in ("pinned", "auto"):
        return None if isinstance(value, bool) else f"{key!r} must be true or false"
    if key in RULE_LISTS:
        return (
            None if _valid_rules(value) else f"{key!r} must be a list of rule strings"
        )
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


def _rule_texts(value: object) -> object:
    """Read a hand-typed ``- shell: git push`` item, a one-key mapping, as its rule."""
    if not isinstance(value, list):
        return value
    return [
        f"{key}: {text}"
        if isinstance(item, dict)
        and len(item) == 1
        and isinstance(key := next(iter(item)), str)
        and isinstance(text := item[key], str)
        else item
        for item in value
    ]


def _valid_rules(value: object) -> TypeGuard[list[str]]:
    """Whether ``value`` is a list of non-empty rule strings."""
    return isinstance(value, list) and all(
        isinstance(rule, str) and rule for rule in value
    )


def _valid_tools(value: object) -> TypeGuard[dict[str, object]]:
    """Whether ``value`` maps only set, on and off, each to its shape."""
    if not isinstance(value, dict) or not set(value) <= {"set", "on", "off"}:
        return False
    if "set" in value and not _list_names(value["set"]):
        return False
    on, off = value.get("on", []), value.get("off", {})
    if not isinstance(on, list) or not all(_text(name) for name in on):
        return False
    return isinstance(off, dict) and all(_text(k) and _text(v) for k, v in off.items())


def _text(value: object) -> bool:
    """Whether ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def _list_names(value: object) -> bool:
    """Whether ``value`` is one list name, or a non-empty list of them."""
    if isinstance(value, list):
        return bool(value) and all(_text(name) for name in value)
    return _text(value)


def _valid_mcp(value: object) -> bool:
    """Whether ``value`` maps only shown/hidden to lists of non-empty strings."""
    return isinstance(value, dict) and all(
        key in MCP_LISTS
        and isinstance(globs, list)
        and all(isinstance(glob, str) and glob for glob in globs)
        for key, globs in value.items()
    )
