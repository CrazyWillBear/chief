"""First-chat setup: whether it is still to be done, and in which chat.

The boot that makes the database leaves a marker in chief's private folder, which
the shell can't reach. The first chat the owner writes in alone claims it, and its
turns there are asked how chief should be until :meth:`FirstSetup.end`.
"""

import json
import logging
from pathlib import Path

from chief.private_file import write_private

logger = logging.getLogger(__name__)

_MARKER = "setup-pending.json"
#: The owner's messages in the claimed chat that are asked.
_MESSAGES = 5


class FirstSetup:
    """The marker, held in memory too: a failing disk never fails a boot or turn."""

    def __init__(self, folder: Path | None = None) -> None:
        """Read the marker.

        Args:
            folder: Chief's private folder; with none, nothing is ever pending.
        """
        self._path = None if folder is None else folder / _MARKER
        self._pending = False
        self._chat: str | None = None
        self._messages = 0
        if self._path is None:
            return
        try:
            saved = json.loads(self._path.read_bytes())
            self._chat, self._messages = saved["chat"], int(saved["messages"])
            self._pending = True
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("could not read %s", self._path, exc_info=True)

    def begin(self) -> None:
        """Make setup pending, claimed by no chat."""
        self._pending, self._chat, self._messages = True, None, 0
        self._save()

    def wrote(self, thread_key: str) -> bool:
        """Count a message the owner wrote alone with chief, claiming the first chat.

        Args:
            thread_key: The chat it is in.

        Returns:
            Whether this message's turn is asked how chief should be.
        """
        if not self._pending or self._chat not in (None, thread_key):
            return False
        self._chat = thread_key
        self._messages += 1
        if self._messages < _MESSAGES:
            self._save()
        else:
            self.end()
        return True

    def wiped(self, thread_key: str) -> None:
        """End setup if its chat was cleared or deleted.

        Args:
            thread_key: The chat wiped.
        """
        if thread_key == self._chat:
            self.end()

    def end(self) -> None:
        """End setup for good."""
        if not self._pending:
            return
        self._pending = False
        if self._path is None:
            return
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not remove %s", self._path, exc_info=True)

    def _save(self) -> None:
        if self._path is None:
            return
        saved = {"chat": self._chat, "messages": self._messages}
        try:
            write_private(self._path, json.dumps(saved).encode(), 0o600)
        except OSError:
            logger.warning("could not write %s", self._path, exc_info=True)
