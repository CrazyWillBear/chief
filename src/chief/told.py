"""A set of names kept across restarts, such as what the owner was told about."""

import json
import logging
import stat
from collections.abc import Iterator
from pathlib import Path

# The gate's writer of a json list of names, reused for the same shape of data.
from chief.gate_store import save_approved as save_names
from chief.persistence.state_dir import state_dir

logger = logging.getLogger(__name__)

#: Far more than any list of names; a bigger file is something else.
_MAX_BYTES = 1_000_000


def _read(path: Path) -> set[str]:
    """The names a file holds; nothing but a list of names is accepted.

    Only a regular file of a sane size is opened: reading a pipe would wait, and boot
    with it.

    Raises:
        OSError: If it is there but can't be read.
        ValueError: If it is or holds anything else.
        RecursionError: If it nests too deep.
    """
    if not path.exists():
        return set()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        raise ValueError(f"{path} is not a file of names")
    names = json.loads(path.read_text())
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError(f"{path} holds no list of names")
    return set(names)


class ToldNames:
    """A set of names in a small json file."""

    def __init__(self, path: Path) -> None:
        """Load the set from ``path``; treat an unreadable file as empty.

        Args:
            path: Json file holding the names.
        """
        self._path = path
        try:
            self._names = _read(path)
        except (OSError, ValueError, RecursionError):
            logger.warning("%s is unreadable; treating no one as told", path)
            self._names = set()

    def __contains__(self, name: object) -> bool:
        """Whether ``name`` is in it."""
        return name in self._names

    def __iter__(self) -> Iterator[str]:
        """Each name in it, as they were when asked."""
        return iter(tuple(self._names))

    def add(self, name: str) -> None:
        """Take ``name`` in and save it."""
        if name not in self._names:
            self._names.add(name)
            self._persist()

    def discard(self, name: str) -> None:
        """Forget it, so the next time is news again."""
        if name in self._names:
            self._names.discard(name)
            self._persist()

    def _persist(self) -> None:
        # Best effort: callers are in their own failure and connect handling, where a
        # write that raised would end them. A file that can't be saved (no right to, a
        # full disk) is logged and the set in memory stays what this run goes by; a
        # restart may then repeat a notice, or skip one.
        try:
            save_names(self._names, self._path)
        except OSError:
            logger.warning(
                "could not save %s; notices are remembered for this run only",
                self._path,
                exc_info=True,
            )


def private_names(db_path: Path, name: str) -> Path:
    """Where chief keeps a file of told names: in its private folder.

    The first call brings in what a regular file of that name in the data dir holds.

    Args:
        db_path: ``config.db_path``.
        name: The file's name.

    Returns:
        The file to give :class:`ToldNames`.
    """
    old, new = db_path.parent / name, state_dir(db_path) / name
    if not new.exists():
        told = ToldNames(new)
        if not old.is_symlink():
            told._names = ToldNames(old)._names
        # Saved even when empty, so the data dir is read this once only.
        told._persist()
    return new
