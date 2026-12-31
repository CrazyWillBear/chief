"""The servers the owner has been told something about, kept across restarts."""

import json
import logging
from pathlib import Path

# The gate's writer of a json list of names, reused for the same shape of data.
from chief.gate_store import save_approved as save_names

logger = logging.getLogger(__name__)


def _read(path: Path) -> set[str]:
    """The names a file holds; nothing but a list of names is accepted.

    Raises:
        OSError: If it is there but can't be read.
        ValueError: If it holds anything else.
    """
    names = json.loads(path.read_text()) if path.exists() else []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError(f"{path} holds no list of names")
    return set(names)


class ToldNames:
    """A set of server names in a small json file."""

    def __init__(self, path: Path) -> None:
        """Load the set from ``path``; treat an unreadable file as empty.

        Args:
            path: Json file holding the names.
        """
        self._path = path
        try:
            self._names = _read(path)
        except (OSError, ValueError):
            logger.warning("%s is unreadable; treating no one as told", path)
            self._names = set()

    def __contains__(self, name: object) -> bool:
        """Whether the owner was told about ``name``."""
        return name in self._names

    def add(self, name: str) -> None:
        """Record that the owner was told about ``name``."""
        self._names.add(name)
        self._persist()

    def discard(self, name: str) -> None:
        """Forget it, so the next time is news again."""
        if name in self._names:
            self._names.discard(name)
            self._persist()

    def _persist(self) -> None:
        # Best effort: callers are in their own failure and connect handling, where a
        # write that raised would end them. An unwritable file (another owner, a full
        # disk) is logged and the set in memory stays what this run goes by; a restart
        # may then repeat a notice, or skip one.
        try:
            save_names(self._names, self._path)
        except OSError:
            logger.warning(
                "could not save %s; notices are remembered for this run only",
                self._path,
                exc_info=True,
            )
