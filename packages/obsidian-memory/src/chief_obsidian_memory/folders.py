"""Which folder of the vault each chat with other people keeps its notes in.

The ties are ``obsidian_memory.chat_folders`` in config.yaml, a vault folder by
thread key, read live: a chat set up a moment ago has its folder on its next turn.
A tie that can't be kept apart from every other is refused, so its chat has no
notes, but its folder still counts as a chat's (:meth:`ChatFolders.keeper`). So does a
note a chat wrote, wherever it is, by the line in its front matter (:data:`STAMP_KEY`).
"""

import errno
import io
import logging
import os
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from functools import cache
from itertools import chain, count
from pathlib import Path
from typing import Any

from chief.config import ConfigError, load_raw, merge_config
from chief.tools.nofollow import open_resolved, real_path

logger = logging.getLogger(__name__)

PEOPLE = "people"
# The front-matter key that marks a note a chat with other people wrote.
STAMP_KEY = "from_chat_with_someone_else"
_NAME_CHARS = 50
# Not allowed in a file name somewhere, or part of an Obsidian link.
_NOT_IN_NAMES = frozenset('/\\:*?"<>|#^[]')


class FolderError(ValueError):
    """A chat's folder can't be used; the text says why."""


class ChatFolders:
    """The chats' folders as config.yaml names them now."""

    def __init__(self, config: Path = Path("config.yaml")) -> None:
        """Read nothing yet.

        Args:
            config: The config file.
        """
        self.config = config
        self._read_at: tuple[int, int] | None = None
        self._usable: dict[str, str] = {}
        self._named: list[str] = []
        self._installed = False
        # The ties already logged as behind a link.
        self._told: set[tuple[str, str]] = set()

    def of(self, thread_key: str, vault: Path) -> str | None:
        """Return a chat's own folder, or None when it has no usable one.

        One behind a link in the vault is not usable, and is logged once.

        Args:
            thread_key: The chat.
            vault: The vault root.

        Raises:
            FolderError: config.yaml can't be read.
        """
        self._refresh()
        folder = self._usable.get(thread_key)
        if folder is None or not _linked(real_path(vault) / folder):
            return folder
        if (thread_key, folder) not in self._told:
            self._told.add((thread_key, folder))
            logger.error(
                "chat_folders: %s has no notes, as a link is on the way to %r",
                thread_key,
                folder,
            )
        return None

    def named(self) -> list[str]:
        """Return every folder a tie names, a refused one's too.

        Raises:
            FolderError: config.yaml can't be read.
        """
        self._refresh()
        return self._named

    def installed(self) -> bool:
        """Whether install.sh has added the server a chat writes its notes with.

        Raises:
            FolderError: config.yaml can't be read.
        """
        self._refresh()
        return self._installed

    def keeper(self, vault: Path) -> Callable[[str], str | None]:
        """Return a lookup of the chat's folder that a note of the vault is in.

        It takes a vault-relative path and gives the folder, "" for a stamped note in
        no chat's folder, or None for a note of the owner's own. A link in the vault
        does not hide where a note is.

        Args:
            vault: The vault root.

        Raises:
            FolderError: config.yaml can't be read.
        """
        root = real_path(vault)
        # As written and as it resolves: either makes the note a chat's. All those as
        # written come first, so a link to a chat's folder does not take its notes.
        written = [(root / folder, folder) for folder in self.named()]
        resolved = [(real_path(path), folder) for path, folder in written]
        places = [
            (_folded(path.relative_to(root).parts), folder)
            for path, folder in written + resolved
            if path.is_relative_to(root) and path != root
        ]

        @cache
        def keeper(rel: str) -> str | None:
            note = real_path(root / rel)
            inside = note.relative_to(root).parts if note.is_relative_to(root) else ()
            spots = (_folded(Path(rel).parts), _folded(inside))
            tied = next(
                (
                    folder
                    for place, folder in places
                    if any(spot[: len(place)] == place for spot in spots)
                ),
                None,
            )
            if tied is not None:
                return tied
            # ponytail: reads each note's head once a lookup; index the stamp with
            # the chunks (a schema change) if a big vault makes recall slow.
            return "" if _stamped_file(note) else None

        return keeper

    def _refresh(self) -> None:
        """Read the ties again if the file changed; log each refused one once."""
        try:
            at = (0, 0)
            if self.config.exists():
                stat = self.config.stat()
                at = (stat.st_mtime_ns, stat.st_size)
            if at == self._read_at:
                return
            raw = load_raw(self.config)
        except Exception as exc:
            # The type only: the error can quote the file, which may hold credentials.
            raise FolderError(
                f"{self.config} can't be read: {type(exc).__name__}"
            ) from None
        block, servers = raw.get("obsidian_memory"), raw.get("mcp_servers")
        ties = block.get("chat_folders") if isinstance(block, Mapping) else None
        if ties is not None and not isinstance(ties, Mapping):
            raise FolderError("obsidian_memory.chat_folders must map chats to folders")
        self._take(ties or {})
        self._installed = isinstance(servers, Mapping) and "chatnotes" in servers
        self._read_at = at

    def _take(self, ties: Mapping[Any, Any]) -> None:
        """Sort the ties into the usable ones and every folder they name."""
        usable = {}
        for thread_key, folder in ties.items():
            others = [f for key, f in ties.items() if key != thread_key]
            problem = (
                "the chat must be written in quotes"
                if not isinstance(thread_key, str)
                else folder_problem(folder, others)
            )
            if problem is None:
                usable[thread_key] = folder
            else:
                logger.error(
                    "chat_folders: %s has no notes, as %s", thread_key, problem
                )
        self._usable = usable
        self._named = [folder for folder in ties.values() if isinstance(folder, str)]


def find_stamp(lines: Iterable[str]) -> str | None:
    """The front-matter line saying a chat with other people wrote a note, if any.

    Args:
        lines: The note's lines.
    """
    lines = iter(lines)
    if next(lines, "").lstrip("\ufeff").rstrip() != "---":
        return None
    for line in lines:
        if line.rstrip() == "---":
            return None
        if line.startswith(f"{STAMP_KEY}:"):
            return line.rstrip()
    return None


def stamp_in(text: str) -> str | None:
    """:func:`find_stamp` in a note's text, split into lines as its file reads."""
    # Not ``splitlines``, which also splits where reading a file doesn't.
    return find_stamp(io.StringIO(text, newline=None))


def folder_problem(folder: object, others: Iterable[object]) -> str | None:
    """Say why a chat may not have a folder, or None when it may.

    Args:
        folder: The vault-relative folder.
        others: The other chats' folders.
    """
    if not isinstance(folder, str) or not folder:
        return "its folder must be a folder of the vault, and not the vault itself"
    parts = folder.split("/")
    # A leading dot also covers "." and "..", an empty part an absolute path.
    if any(not part or part[0] == "." for part in parts):
        return f"{folder!r} must be a plain path inside the vault, with no . or .."
    if "\\" in folder or not folder.isprintable():
        return f"{folder!r} has a character a folder may not have"
    mine = _folded(parts)
    for other in others:
        if isinstance(other, str) and _overlap(mine, _folded(Path(other).parts)):
            return f"{folder!r} is the same as, inside or around another chat's folder"
    return None


@contextmanager
def open_folder(vault: Path, folder: str, *, make: bool = False) -> Iterator[int]:
    """Open a folder of the vault, following no link inside the vault.

    Args:
        vault: The vault root.
        folder: The vault-relative folder; "" is the root.
        make: Create it if it is missing.

    Yields:
        A directory descriptor, closed after.

    Raises:
        OSError: It is missing, not a folder, or behind a link.
    """
    path = real_path(vault) / folder
    if _linked(path):
        raise OSError(errno.ELOOP, "a link is on the way to it", str(path))
    if make:
        path.mkdir(parents=True, exist_ok=True)
    folder_fd = open_resolved(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield folder_fd
    finally:
        os.close(folder_fd)


def planned_folder(
    vault: Path, folders: ChatFolders, name: str
) -> tuple[str, str | None]:
    """Pick the folder a new tie would make for a chat.

    Args:
        vault: The vault root.
        folders: The ties there are.
        name: The person's or group's display name, which may be their own words.

    Returns:
        A folder nothing has yet, and the one of that very name if it was taken.

    Raises:
        FolderError: config.yaml can't be read, or ``people`` can't be used.
    """
    shown = "".join(
        " " if c in _NOT_IN_NAMES or not c.isprintable() else c for c in name
    )
    base = " ".join(shown.split())[:_NAME_CHARS].strip(" .") or "chat"
    taken = {_folded(Path(folder).parts) for folder in folders.named()}
    try:
        with open_folder(vault, PEOPLE) as folder_fd:
            taken |= {_folded((PEOPLE, entry)) for entry in os.listdir(folder_fd)}
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise FolderError(f"{PEOPLE}/ in the vault can't be used: {exc}") from exc
    names = chain([base], (f"{base} {n}" for n in count(2)))
    free = next(n for n in names if _folded((PEOPLE, n)) not in taken)
    return f"{PEOPLE}/{free}", None if free == base else f"{PEOPLE}/{base}"


def tie(vault: Path, folders: ChatFolders, thread_key: str, name: str) -> str:
    """Make a new folder for a chat and save the tie; one it has is kept.

    Args:
        vault: The vault root.
        folders: The ties there are.
        thread_key: The chat.
        name: The person's or group's display name.

    Returns:
        The chat's folder.

    Raises:
        FolderError: The folder could not be made, or the tie not saved.
    """
    if (held := folders.of(thread_key, vault)) is not None:
        return held
    folder, _ = planned_folder(vault, folders, name)
    try:
        with open_folder(vault, PEOPLE, make=True) as parent:
            # Fails on one made since it was picked, so none is tied unseen.
            os.mkdir(Path(folder).name, dir_fd=parent)
    except OSError as exc:
        raise FolderError(f"{folder} could not be made: {exc}") from exc
    try:
        tie_folder(vault, folders, thread_key, folder)
    except FolderError:
        with suppress(OSError):
            (real_path(vault) / folder).rmdir()
        raise
    return folder


def tie_folder(vault: Path, folders: ChatFolders, thread_key: str, folder: str) -> None:
    """Save which folder a chat has, replacing the one it had.

    Args:
        vault: The vault root.
        folders: The ties there are.
        thread_key: The chat.
        folder: The vault-relative folder.

    Raises:
        FolderError: The folder may not be this chat's, or the write failed.
    """
    held = folders.of(thread_key, vault)
    others = [other for other in folders.named() if other != held]
    problem = folder_problem(folder, others)
    if problem is None and _linked(real_path(vault) / folder):
        problem = f"a link is on the way to {folder!r}"
    if problem:
        raise FolderError(problem)
    ties = {"obsidian_memory": {"chat_folders": {thread_key: folder}}}
    try:
        merge_config(ties, folders.config)
    except (ConfigError, OSError) as exc:
        raise FolderError(f"{folders.config} could not be changed: {exc}") from exc


def _linked(path: Path) -> bool:
    """Whether a link is on the way to a path under a resolved root."""
    return real_path(path) != path


def _stamped_file(path: Path) -> bool:
    """Whether the note at a path is stamped; one gone or unreadable counts."""
    try:
        if not path.is_file():
            return True
        with path.open(encoding="utf-8", errors="replace") as note:
            return find_stamp(note) is not None
    except OSError:
        return True


def _folded(parts: Iterable[str]) -> tuple[str, ...]:
    """Path parts as a disk that ignores case and Unicode form compares them."""
    return tuple(
        unicodedata.normalize("NFC", unicodedata.normalize("NFC", part).casefold())
        for part in parts
    )


def _overlap(one: tuple[str, ...], other: tuple[str, ...]) -> bool:
    """Whether two folders are the same, or one is inside the other."""
    shorter = min(len(one), len(other))
    return one[:shorter] == other[:shorter]
