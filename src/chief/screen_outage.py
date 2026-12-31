"""What the owner hears, and the audit log keeps, when the tool screen withholds."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from chief.audit import AuditLog
from chief.persistence.stopping import finish_tasks

logger = logging.getLogger(__name__)


class ScreenOutage:
    """Audits each withheld tool result and tells the owner once per outage.

    An outage starts at the first withhold and ends at the next real verdict;
    the owner gets one message at each end. Sends run in the background, so a
    slow channel never delays a tool result.
    """

    def __init__(self, audit: AuditLog | None = None) -> None:
        """Start with the screen up and nowhere to send.

        Args:
            audit: Log each withhold is recorded in; never the content.
        """
        self._audit = audit
        self._send: Callable[[str], Awaitable[None]] | None = None
        self._down_since: datetime | None = None
        self._sends: set[asyncio.Task[None]] = set()

    def attach(self, send: Callable[[str], Awaitable[None]]) -> None:
        """Set how a notice reaches the owner.

        Args:
            send: Delivers one message to the owner.
        """
        self._send = send

    async def withheld(self, tool: str, why: str) -> None:
        """Record one withheld result; the first of an outage notifies.

        Args:
            tool: Name of the tool whose result was withheld.
            why: ``unavailable``, ``timeout``, ``error`` or ``runner``.
        """
        try:
            if self._audit is not None:
                self._audit.record(
                    "screen_withheld", where=f"screen:tool:{tool}", why=why
                )
        except Exception:
            logger.exception("screen: audit write failed")
        if self._down_since is None:
            self._down_since = datetime.now().astimezone()
            self._notify(
                f"injection screen down since {self._down_since:%Y-%m-%d %H:%M}; "
                "tool results are being withheld"
            )

    async def recovered(self) -> None:
        """Note a real verdict, telling the owner if an outage just ended."""
        if self._down_since is not None:
            self._down_since = None
            self._notify("injection screen is back; tool results are screened again.")

    async def drain(self) -> None:
        """Wait for the notices still being sent (see ``finish_tasks``)."""
        await finish_tasks(self._sends)

    def _notify(self, text: str) -> None:
        send = self._send
        if send is None:
            return

        async def deliver() -> None:
            try:
                await send(text)
            except Exception:
                logger.exception("failed to send the screen outage notice")

        task = asyncio.create_task(deliver())
        self._sends.add(task)
        task.add_done_callback(self._sends.discard)
