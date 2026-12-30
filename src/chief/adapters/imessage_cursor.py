"""Where chief is in each Messages store it polls.

The persisted rowid cursor the at-most-once contract hangs on, and the
per-store pairing of a ``chat.db`` with its own cursor. Split from
:mod:`.imessage_store` — that module is the read layer (SQL and decoding),
this one is position.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from chief.adapters.imessage_store import (
    PolledRow,
    fetch_rows,
    head_rowid,
    last_rowid_sent_by,
)
from chief.config_history import write_private

__all__ = ["RowCursor", "Store"]

logger = logging.getLogger(__name__)


class RowCursor:
    """The persisted rowid cursor; saving at read is the at-most-once contract."""

    def __init__(self, path: Path) -> None:
        """Bind the cursor to its file.

        Args:
            path: File the rowid is persisted in.
        """
        self._path = path

    def load(self) -> int | None:
        """Read the saved rowid.

        Returns:
            The saved rowid, or None when no file has been saved yet.

        Raises:
            ValueError: If the file is empty or does not hold a rowid.
        """
        if not self._path.exists():
            return None
        try:
            return int(self._path.read_text())
        except ValueError:
            raise ValueError(f"{self._path} does not hold a rowid") from None

    def mtime(self) -> float:
        """Return when the file was last written, in epoch seconds."""
        return self._path.stat().st_mtime

    def start(self) -> "RowCursor":
        """Return the cursor holding where this one first started.

        Returns:
            A cursor beside this one, for the rowid a first boot began at.
        """
        return RowCursor(self._path.with_name(self._path.name + ".base"))

    def save(self, value: int) -> None:
        """Persist a rowid by an fsynced rename, so a crash never leaves it short.

        Args:
            value: Rowid to store.
        """
        write_private(self._path, str(value).encode(), 0o600)


@dataclass
class Store:
    """One ``chat.db`` chief polls, with its own cursor.

    Rowids are per-store, so two stores need two cursors — one shared cursor
    would skip rows in whichever store is behind. ``mine`` is False for the
    owner's store, which chief reads so the owner's existing monitors keep
    working; see the adapter for what it drops from there.
    """

    db_path: Path
    cursor: RowCursor
    position: int = 0
    mine: bool = True
    base: int = 0

    def prime(self) -> None:
        """Load the cursor, or start at the store's head — no history replay.

        ``base`` is where a first boot started: rows at or below it were
        skipped, never read. An install from before it was recorded reads 0.
        A cursor that is empty or garbled resumes after the last row sent
        before its last write, so nothing waiting is skipped or read again.
        """
        head = head_rowid(self.db_path)
        try:
            saved = self.cursor.load()
        except ValueError as exc:
            saved = self._resume_point(exc)
        if saved is None:
            self.position = self.base = head
            self.cursor.start().save(self.base)
        if saved is not None and saved > head:
            # Saved against another chat.db (data/ moved to chief's own
            # account, or the db rebuilt): trusted here it would hide every
            # row below it, so start over as a first boot would.
            logger.warning(
                "imessage: cursor %d is past %s's head %d; starting at its head",
                saved,
                self.db_path,
                head,
            )
            saved = None
        if saved is None:
            self.position = self.base = head
            self.cursor.start().save(self.base)
        else:
            self.position = saved
            self.base = self._base()
        self.cursor.save(self.position)

    def _base(self) -> int:
        """Return where the first boot started; 0 when unknown or unreadable."""
        try:
            return self.cursor.start().load() or 0
        except ValueError as exc:
            logger.warning("imessage: %s; treating its start as 0", exc)
            return 0

    def _resume_point(self, cause: ValueError) -> int:
        """Return where an unreadable cursor resumes.

        Its mtime is the last write, so the rows sent before it were handled and
        the rows sent after it are still waiting.

        Args:
            cause: Why the cursor would not read.

        Returns:
            The rowid to resume after, 0 when every row was sent after the write.
        """
        rowid = last_rowid_sent_by(self.db_path, self.cursor.mtime())
        logger.warning(
            "imessage: %s; resuming after row %d, the last one sent before it "
            "was written",
            cause,
            rowid,
        )
        return rowid

    def fetch(self) -> list[PolledRow]:
        """Read the rows past the current position.

        Returns:
            The new rows, oldest first.
        """
        return fetch_rows(self.db_path, self.position)

    def advance(self, rowid: int) -> None:
        """Move the position forward and persist it.

        Args:
            rowid: The new position.
        """
        self.position = rowid
        self.cursor.save(rowid)
