"""The servers the owner has been told something about, kept across restarts."""

import logging
from pathlib import Path

# The gate's json-list-of-names persistence, reused for the same shape of data.
from chief.gate_store import load_approved as load_names
from chief.gate_store import save_approved as save_names

logger = logging.getLogger(__name__)


class ToldNames:
    """A set of server names in a small json file."""

    def __init__(self, path: Path) -> None:
        """Load the set from ``path``; treat an unreadable file as empty.

        Args:
            path: Json file holding the names.
        """
        self._path = path
        try:
            self._names = load_names(path)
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
