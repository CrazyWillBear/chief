"""Texts chief sent while its desktop was closed, kept until Messages can send them."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from chief.config_history import write_private

logger = logging.getLogger(__name__)

#: How long a text that fails is tried again.
GIVE_UP_SECONDS = 24 * 3600.0


@dataclass(frozen=True)
class HeldText:
    """One text waiting to be sent.

    Attributes:
        thread_key: Handle to send it to.
        text: The message, saying when chief wrote it.
        failing_since: Unix time it first failed to send, if it did.
    """

    thread_key: str
    text: str
    failing_since: float | None = None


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
        self._save([*self._load(), HeldText(thread_key, f"[{written}] {text}")])

    async def send_all(
        self,
        send: Callable[[str, str], Awaitable[None]],
        give_up: Callable[[HeldText], Awaitable[bool]],
    ) -> bool:
        """Try every text once, forgetting each that is out.

        Args:
            send: Sends ``(thread_key, text)``.
            give_up: Told of a text that failed for too long; the text is kept until
                this says the owner knows.

        Returns:
            Whether none is left.
        """
        left: list[HeldText] = []
        held = self._load()
        while held:
            text = held.pop(0)
            try:
                await send(text.thread_key, text.text)
            except Exception:
                logger.exception("could not send a held text")
                since = text.failing_since or time.time()
                too_long = time.time() - since >= GIVE_UP_SECONDS
                if not (too_long and await give_up(text)):
                    left.append(replace(text, failing_since=since))
            self._save([*left, *held])
        return not left

    def _load(self) -> list[HeldText]:
        try:
            return [HeldText(**text) for text in json.loads(self._path.read_text())]
        except FileNotFoundError:
            return []
        except (ValueError, TypeError):
            # Else it would stop every later text too.
            logger.exception("unreadable held texts; moved aside")
            self._path.replace(self._path.with_suffix(".unreadable"))
            return []

    def _save(self, held: list[HeldText]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self._path, json.dumps([*map(asdict, held)]).encode(), 0o600)
