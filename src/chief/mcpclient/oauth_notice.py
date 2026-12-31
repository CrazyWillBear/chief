"""Telling the owner a server needs login: once per wall, across restarts."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from chief.mcpclient.oauth_types import Send, Surface
from chief.mcpclient.told import ToldNames

logger = logging.getLogger(__name__)

#: How long a notice may take to send. A channel that hangs must not keep the
#: supervisor from listening for the owner's /login.
NOTICE_TIMEOUT_SECONDS = 10.0

#: Says a text to the owner; raises if it could not.
Tell = Callable[[str], Awaitable[None]]


class Notices:
    """Remember which "needs login" notices were sent, in a small json file.

    A server that stays logged out must not text the owner on every boot, so a
    notice is due once; a successful login clears it, because the *next* wall is
    news again. A logout the owner asked for is marked sent: they know.
    """

    def __init__(self, send: Send, target: Surface, path: Path) -> None:
        """Load the notified set from ``path``; treat an unreadable file as empty.

        Args:
            send: Delivers a notice to a surface.
            target: Surface that gets the notices.
            path: Json file holding the names already notified.
        """
        self._send = send
        self._target = target
        self._sent = ToldNames(path)

    def due(self, server: str) -> bool:
        """Return whether the owner has not yet been told ``server`` needs login."""
        return server not in self._sent

    async def send(self, server: str) -> None:
        """Tell the owner ``server`` needs login; a dead channel is logged, not raised.

        A notice that did not go out stays due.

        Args:
            server: Name of the parked server.
        """
        text = (
            f"{server.capitalize()} needs login. "
            f'Say "connect {server}" or /login {server}.'
        )
        try:
            await asyncio.wait_for(
                self._send(self._target, text), NOTICE_TIMEOUT_SECONDS
            )
        except Exception:
            logger.exception("could not tell the owner %s needs login", server)
            return
        self.mark(server)

    def mark(self, server: str) -> None:
        """Record that the owner knows ``server`` needs login.

        Args:
            server: Name of the server.
        """
        self._sent.add(server)

    def clear(self, server: str) -> None:
        """Forget ``server``'s notice, so its next login wall is news again.

        Args:
            server: Name of the server.
        """
        self._sent.discard(server)
