"""Owner texts chief sent while its desktop was closed, kept until Messages can send."""

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from chief.agent.text_owner import Unconfirmed
from chief.private_file import write_private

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
        unconfirmed: Whether it may be out already, so it is not sent again.
    """

    thread_key: str
    text: str
    failing_since: float | None = None
    unconfirmed: bool = False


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

    def waiting(self, thread_key: str) -> bool:
        """Say whether a text to a handle is still kept.

        Args:
            thread_key: The handle.

        Returns:
            True until its last text is out or given up on.
        """
        return any(text.thread_key == thread_key for text in self._load())

    async def send_all(
        self,
        send: Callable[[str, str], Awaitable[None]],
        give_up: Callable[[HeldText], Awaitable[bool]],
    ) -> bool:
        """Try every text once, forgetting each that is out.

        Args:
            send: Sends ``(thread_key, text)``.
            give_up: Told of a text that failed for too long or was not confirmed;
                the text is kept until this says the owner knows.

        Returns:
            Whether none is left.
        """
        left: list[HeldText] = []
        held = self._load()
        while held:
            text = held.pop(0)
            lost = text.unconfirmed
            try:
                if not lost:
                    await send(text.thread_key, text.text)
            except Unconfirmed:
                logger.warning("a held text was not confirmed; not sending it again")
                lost, text = True, replace(text, unconfirmed=True)
                self._save([*left, text, *held])
            except Exception:
                logger.exception("could not send a held text")
                since = text.failing_since or time.time()
                text = replace(text, failing_since=since)
                lost = time.time() - since >= GIVE_UP_SECONDS
                if not lost:
                    left.append(text)
            if lost and not await give_up(text):
                left.append(text)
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
