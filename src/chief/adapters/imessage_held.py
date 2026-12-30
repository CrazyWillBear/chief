"""Texts chief sent while its desktop was closed, kept until Messages can send them."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from chief.config_history import write_private

logger = logging.getLogger(__name__)


class HeldTexts:
    """The texts waiting on disk, oldest first."""

    def __init__(self, path: Path) -> None:
        """Set up the list; the file is made by the first text.

        Args:
            path: The file they are kept in.
        """
        self._path = path

    def add(self, thread_key: str, text: str) -> None:
        """Keep a text, saying when chief wrote it.

        Args:
            thread_key: Handle to send it to.
            text: The message body.
        """
        written = time.strftime("%b %d, %H:%M")
        self._save([*self._load(), [thread_key, f"[{written}] {text}"]])

    async def send_all(self, send: Callable[[str, str], Awaitable[None]]) -> None:
        """Send every text, forgetting each once it is out.

        Args:
            send: Sends ``(thread_key, text)``; its error ends this and keeps the
                text it failed on.
        """
        while held := self._load():
            await send(*held[0])
            self._save(held[1:])

    def _load(self) -> list[list[str]]:
        try:
            held: list[list[str]] = json.loads(self._path.read_text())
        except FileNotFoundError:
            return []
        except ValueError:
            # Else it would stop every later text too.
            logger.exception("unreadable held texts; moved aside")
            self._path.replace(self._path.with_suffix(".unreadable"))
            return []
        return held

    def _save(self, held: list[list[str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self._path, json.dumps(held).encode(), 0o600)
