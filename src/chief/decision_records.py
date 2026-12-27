"""What auto mode's judge read and scored, kept for seven days.

``auto-tool-approval`` writes one file per judged call and its report reads them
back. They hold conversation text: only chief's user may read them, boot hides
the folder from the shell and the file tools (``boot/walls.py``) and instance
history leaves it out. This lives in core, not the package, so the path those
share is written once, and old records go even when the package is off.
"""

import asyncio
import json
import logging
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chief.classifier_checks import Checked
from chief.provider.base import ToolCall
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

#: The records' folder, relative to the instance.
DECISIONS_DIR = "data/hooks/auto-tool-approval/records"
_KEEP_SECONDS = 7 * 24 * 3600
_SWEEP_SECONDS = 3600.0


class DecisionRecords:
    """The record files in one folder."""

    def __init__(self, folder: Path) -> None:
        """Bind to a folder; nothing is made until a record is written.

        Args:
            folder: Where the records are.
        """
        self._folder = folder
        self._sweeper: asyncio.Task[None] | None = None

    def add(
        self,
        call: ToolCall,
        context: ToolContext,
        judge_input: str,
        checked: Checked | None,
    ) -> None:
        """Write one judged call. A write that fails is logged, never raised.

        Args:
            call: The judged call.
            context: Its session.
            judge_input: Exactly what the classifier read.
            checked: What the classifier answered; None when it failed.
        """
        now = datetime.now(UTC)
        answered_by = None
        checks: dict[str, dict[str, float | None]] = {}
        tripped: list[str] = []
        if checked is not None:
            answered_by = "model" if checked.scores is None else "typesafe"
            scores = checked.scores or {}
            checks = {
                c.name: {"score": scores.get(c.name), "threshold": c.threshold}
                for c in checked.checks
            }
            tripped = [c.name for c in checked.tripped]
        # Named like the audit log's fields, which the report matches on.
        record = {
            "ts": now.isoformat(),
            "thread": context.thread_key,
            "subagent": context.subagent,
            "tool": call.name,
            "arguments": call.arguments,
            "input": judge_input,
            "answered_by": answered_by,
            "checks": checks,
            "tripped": tripped,
        }
        try:
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            # mkstemp makes the file readable by its owner only.
            handle, _ = tempfile.mkstemp(".json", f"{now:%Y%m%dT%H%M%S}-", self._folder)
            with os.fdopen(handle, "w") as file:
                json.dump(record, file, default=str)
        except OSError:
            logger.warning("could not record an auto mode decision", exc_info=True)

    def read(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Read every record.

        Returns:
            The records by id (their file's stem), and the names of the files
            that could not be read.

        Raises:
            OSError: The folder could not be listed.
        """
        found: dict[str, dict[str, Any]] = {}
        unreadable = []
        for path in self._files():
            try:
                found[path.stem] = json.loads(path.read_text())
            except (OSError, ValueError):
                logger.warning("could not read the record %s", path, exc_info=True)
                unreadable.append(path.name)
        return found, unreadable

    def sweep(self) -> None:
        """Delete every file written seven days ago or longer."""
        oldest = time.time() - _KEEP_SECONDS
        try:
            files = self._files()
        except OSError:
            logger.warning("could not list %s", self._folder, exc_info=True)
            return
        for path in files:
            try:
                # The file's age, so one that can't be read goes too.
                if path.stat().st_mtime <= oldest:
                    path.unlink()
            except OSError:
                logger.warning("could not delete %s", path, exc_info=True)

    def start(self) -> None:
        """Sweep now and hourly until :meth:`stop`."""
        self._sweeper = asyncio.create_task(self._sweep_forever())

    async def stop(self) -> None:
        """Cancel the sweeping and wait for it to end."""
        if self._sweeper is not None:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except asyncio.CancelledError:
                pass

    async def _sweep_forever(self) -> None:
        while True:
            self.sweep()
            await asyncio.sleep(_SWEEP_SECONDS)

    def _files(self) -> list[Path]:
        try:
            return sorted(self._folder.iterdir())
        except FileNotFoundError:
            return []
