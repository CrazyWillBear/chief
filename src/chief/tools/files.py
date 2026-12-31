"""The agent's file tools: read_file (read-only) and write/edit (gated).

What a chat and its subagents reach is its ``files`` permission (``confine``): its
own folders, the default with other people, or every path the OS user can, not just
the repo. The approval gate guards where writes land then, and cards one outside a
chat's own folders wherever other people write. Those may never have the setup files
in their own folder written (``kept``).

``read_file`` is ``read_only`` so the gate auto-approves it. There is no grep
tool: searching goes through the gated ``shell``. Edits to config, packages and
prompts are inert until a ``restart`` loads them.

In every chat, nothing under the instance's ``secrets/`` or a
``shell.blocked_paths`` dir comes back through read_file or edit_file — the
same paths the shell sandbox hides, nor anything under ``/proc``. The check is
by file identity (device + inode), not path text, so symlinks, ``..``, a different
letter case on macOS, firmlinks, and hardlinks all land on the refusal. write_file
may still store a new secret there, where only the owner writes in the chat. A
``sealed`` folder (auto mode's decision records) is refused to all three, and what
holds other chats' messages (``private``) to a chat that may not read them.

The tools follow no symlink when they open a file (``nofollow``): the gate
(``CoreRules.pin``) and ``read_file`` resolve the path first, so the file that
was checked is the one opened, even with the shell swapping links meanwhile.
"""

import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from chief.home import chief_home
from chief.permissions import ReadsAll
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry
from chief.tools.nofollow import open_resolved, real_path

_READ_SPEC = ToolSpec(
    name="read_file",
    description=(
        "Read any file the OS user can — your own source, a package manifest, "
        "anything on the machine except the instance's secrets/ and the owner's "
        "blocked paths, or other chats' messages if you may not read those. "
        "Path is absolute or relative to the instance dir (`{home}`). "
        "Some chats, most with other people in them, reach only their own folder."
    ),
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
    read_only=True,
)

_WRITE_SPEC = ToolSpec(
    name="write_file",
    description=(
        "Write `content` to `path`, replacing it whole and creating parent "
        "dirs. Writes anywhere you have permission (some chats, most with other "
        "people in them: only in their own folder). Config, package and prompt "
        "changes are inert until you `restart`."
    ),
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["path", "content"],
    },
)

_EDIT_SPEC = ToolSpec(
    name="edit_file",
    description=(
        "Replace every occurrence of `old` with `new` in `path` — a targeted "
        "edit that leaves the rest of the file untouched. Errors if `old` is "
        "absent. Config, package and prompt changes are inert until you `restart`."
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old": {"type": "string"},
            "new": {"type": "string"},
        },
        "required": ["path", "old", "new"],
    },
)


class Reach(NamedTuple):
    """Which files a chat's file tools reach.

    Attributes:
        own: The chat's own folders, resolved, its session folder first. A link
            swapped in for one since then is not followed.
        anywhere: Whether it reaches any path, not just those.
        guests: Whether other people write in the chat.
        closed: Folders such a chat never writes in.
        private: Folders and files such a chat neither reads nor writes.
        shared: Its squad's shared folder, which the shell of a chat with other
            people only reads; the file tools reach it only where ``own`` holds it.
    """

    own: tuple[Path, ...] = ()
    anywhere: bool = True
    guests: bool = False
    closed: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    shared: tuple[Path, ...] = ()

    def is_own(self, target: Path) -> bool:
        """Whether a resolved path is in one of the chat's own folders.

        Args:
            target: The path, resolved.
        """
        return any(target.is_relative_to(folder) for folder in self.own)

    def refusal(self, target: Path) -> str | None:
        """Say why the chat does not reach a resolved path; None when it does.

        Args:
            target: The path, resolved.
        """
        if self.guests and is_within(target, self.private):
            return (
                f"{target} is config or in a private folder; this chat may not open it"
            )
        if self.anywhere or self.is_own(target):
            return None
        folders = " and ".join(str(folder) for folder in self.own)
        return f"in this chat, file tools only reach {folders}"

    def write_refusal(self, target: Path) -> str | None:
        """Say why the chat does not write to a resolved path; None when it does.

        Args:
            target: The path, resolved.
        """
        if self.guests and is_within(target, self.closed):
            return _closed_text(str(target), "write")
        return self.refusal(target)


def _closed_text(path: str, verb: str) -> str:
    return f"{path} is in secrets/, a blocked path or /proc; you may not {verb} it"


#: The running programs' own files, chief's too: no chat's file tools open them.
PROC = Path("/proc")

# What a call's chat reaches. It raises to refuse the call.
Confine = Callable[[ToolContext | None], Awaitable[Reach]]


async def _anywhere(_context: ToolContext | None) -> Reach:
    return Reach()


def is_within(path: Path, roots: Sequence[Path]) -> bool:
    """Whether ``path`` is, or is inside, any of ``roots``.

    Args:
        path: The file or directory in question; it need not exist.
        roots: Directories (or files); they need not exist either.

    Returns:
        True when the resolved path is under a resolved root, or it or one of
        its parents is the same file as a root (device + inode).
    """
    # Identity too, not just text: a string check misses a differently cased
    # spelling on a case-insensitive disk (macOS) and firmlinks.
    target = real_path(path)
    if any(target.is_relative_to(real_path(root)) for root in roots):
        return True
    stats = []
    for root in roots:
        try:
            stats.append(root.stat())
        except OSError:
            continue  # absent: only the path test above can match it
    for candidate in (target, *target.parents):
        try:
            stat = candidate.stat()
        except OSError:
            continue  # this part doesn't exist (yet); keep walking up
        if any(os.path.samestat(stat, d) for d in stats):
            return True
    return False


def _is_hidden(path: Path, hidden: Sequence[Path]) -> bool:
    """Also true for a hardlink elsewhere to a file in a ``hidden`` directory."""
    if is_within(path, hidden):
        return True
    # ponytail: rescans the hidden dirs per call; fine for a handful of keys,
    # cache the inode set if one of them ever gets large.
    try:
        here = real_path(path).stat()
    except OSError:
        return False
    return any(
        os.path.samestat(here, inner.stat())
        for folder in hidden
        if folder.is_dir()
        for inner in folder.rglob("*")
        if inner.is_file()
    )


def _read(target: Path) -> str:
    with os.fdopen(open_resolved(target, os.O_RDONLY)) as handle:
        return handle.read()


def _write(target: Path, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    with os.fdopen(open_resolved(target, flags, make_parents=True), "w") as handle:
        handle.write(content)


def register_file_tools(
    registry: ToolRegistry,
    root: Path,
    blocked: Sequence[Path] = (),
    sealed: Sequence[Path] = (),
    confine: Confine = _anywhere,
    kept: Sequence[str] = (),
    private: Sequence[Path] = (),
    reads_all: ReadsAll | None = None,
) -> None:
    """Register read_file (read-only) and write_file/edit_file.

    Relative paths resolve against ``root``; absolute paths reach anywhere.

    Args:
        registry: The registry to add the tools to.
        root: Directory relative paths resolve against.
        blocked: Directories refused like ``secrets/`` (``shell.blocked_paths``).
        sealed: Directories no tool reads or writes.
        confine: Says what a call's chat reaches.
        kept: File names in its session folder that a chat with other people may read
            but not write.
        private: What only a chat that may read every chat reads or writes.
        reads_all: Whether a thread may; None = none may.
    """
    hidden = (root / "secrets", *blocked)
    kept_names = {name.casefold() for name in kept}

    def resolve(path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else root / p

    async def reach(
        path: str, context: ToolContext | None, *, writing: bool
    ) -> Path | str:
        """The file a call opens, or why its chat may not."""
        chat = await confine(context)
        target = real_path(resolve(path))
        if problem := chat.write_refusal(target) if writing else chat.refusal(target):
            return f"error: {problem}"
        if writing and chat.guests:
            if _is_hidden(target, hidden):
                return refused(path, "write")
            setup = target.name.casefold() in kept_names
            if setup and target.is_relative_to(chat.own[0]):
                return (
                    f"error: {target.name} is this chat's own setup; you may not "
                    "write it"
                )
        # As it was judged and carded: a link swapped in since then is refused when
        # the file is opened, never followed. A read is judged here, so it opens that.
        return target if not writing or chat.is_own(target) else resolve(path)

    def refused(path: str, verb: str = "read") -> str:
        return f"error: {_closed_text(path, verb)}"

    # Not part of ``hidden``: its hardlink scan would stat every file in them.
    async def closed(target: Path, context: ToolContext | None) -> bool:
        if is_within(target, (*sealed, PROC)):
            return True
        if not is_within(target, private):
            return False
        if context is None or reads_all is None:
            return True
        return not await reads_all(context.thread_key)

    async def unreadable(target: Path, context: ToolContext | None) -> bool:
        return await closed(target, context) or _is_hidden(target, hidden)

    async def read_file(path: str, context: ToolContext | None = None) -> str:
        target = await reach(path, context, writing=False)
        if isinstance(target, str):
            return target
        if await unreadable(target, context):
            return refused(path)
        if not target.is_file():
            return f"error: no such file: {path}"
        try:
            return _read(target)
        except (OSError, UnicodeDecodeError) as exc:
            return f"error: cannot read {path}: {exc}"

    async def write_file(
        path: str, content: str, context: ToolContext | None = None
    ) -> str:
        target = await reach(path, context, writing=True)
        if isinstance(target, str):
            return target
        if await closed(target, context):
            return refused(path, "write")
        try:
            _write(target, content)
        except OSError as exc:
            return f"error: cannot write {path}: {exc}"
        return f"wrote {path} ({len(content)} bytes)"

    async def edit_file(
        path: str, old: str, new: str, context: ToolContext | None = None
    ) -> str:
        target = await reach(path, context, writing=True)
        if isinstance(target, str):
            return target
        if await unreadable(target, context):
            return refused(path)
        if not target.is_file():
            return f"error: no such file: {path}"
        try:
            text = _read(target)
        except (OSError, UnicodeDecodeError) as exc:
            return f"error: cannot read {path}: {exc}"
        count = text.count(old)
        if count == 0:
            return f"error: `old` not found in {path}"
        try:
            _write(target, text.replace(old, new))
        except OSError as exc:
            return f"error: cannot write {path}: {exc}"
        return f"edited {path} ({count} replacement(s))"

    home = str(chief_home())
    described = _READ_SPEC.description.replace("{home}", home)
    spec = replace(_READ_SPEC, description=described)
    registry.register(Tool(spec, read_file, wants_context=True))
    registry.register(Tool(_WRITE_SPEC, write_file, wants_context=True))
    registry.register(Tool(_EDIT_SPEC, edit_file, wants_context=True))
