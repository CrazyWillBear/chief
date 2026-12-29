"""Tell the owner when the shell sandbox turns off, or back on."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

logger = logging.getLogger("chief.tools.shell.sandbox")

#: File (next to the database) holding the last sandbox status the owner was told.
SANDBOX_STATUS = "shell-sandbox-status"
#: How long the status notice may take to send; a hung channel can't stall boot.
_NOTICE_TIMEOUT_SECONDS = 10.0


class SandboxNotice:
    """Message the owner when the sandbox status changes between boots.

    The last status is kept in a small file (``ok`` or the problem). A first
    boot with a healthy sandbox is quiet; a notice that fails to send leaves the
    file alone, so the next boot tries again.
    """

    def __init__(self, path: Path, send: Callable[[str], Awaitable[None]]) -> None:
        """Remember where the status lives and how to reach the owner.

        Args:
            path: File holding the last status the owner was told.
            send: Delivers one message to the owner.
        """
        self._path = path
        self._send = send

    async def check(self, problem: str | None) -> None:
        """Compare ``problem`` to the last status; on a change, tell the owner.

        Args:
            problem: Why the shell is unsandboxed, or None when it is sandboxed.
        """
        if problem is not None:
            logger.warning("shell is NOT sandboxed: %s", problem)
        status = problem or "ok"
        try:
            last = self._path.read_text().strip()
        except OSError:
            last = "ok"
        if status == last:
            return
        if problem is None:
            text = (
                "Shell sandbox is back on: commands can't read secrets/, reach "
                "the network, or change chief's code and safety files again."
            )
        else:
            text = (
                f"⚠ Shell is NOT sandboxed ({problem}). Commands can read "
                "secrets/ and the blocked login folders, reach the network, and change "
                "chief's code and safety files until this is fixed."
            )
        try:
            await asyncio.wait_for(self._send(text), _NOTICE_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("could not tell the owner the shell sandbox status")
            return
        try:
            self._path.write_text(status)
        except OSError:
            logger.warning("could not save %s; may repeat the notice", self._path)
