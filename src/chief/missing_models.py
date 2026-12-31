"""The chats set to a model that is missing, and telling the owner of each once.

Such a chat runs on the default model (``ModelDefaults.own``) and keeps its choice.
"""

import json
import logging

from chief.agent.manager import SessionManager
from chief.dispatch import Dispatcher
from chief.told import ToldNames

logger = logging.getLogger(__name__)


class MissingModels:
    """Looks through the chats' stored models."""

    def __init__(
        self,
        manager: SessionManager,
        dispatcher: Dispatcher,
        told: ToldNames,
        owner: tuple[str, str],
    ) -> None:
        """Bind to the chats and the owner's own one.

        Args:
            manager: Knows the chats, their files and what is missing.
            dispatcher: Posts the notice.
            told: The chat and model pairs the owner was told of.
            owner: The ``(channel, thread)`` only the owner reads, where the
                notice goes whichever chats it is about.
        """
        self._manager = manager
        self._dispatcher = dispatcher
        self._told = told
        self._owner = owner

    async def stored(self) -> list[tuple[str, str]]:
        """Return each chat with a model of its own, missing or not, and that model."""
        files = self._manager.files
        return [
            (row["thread"], model)
            for row in await self._manager.list_sessions()
            if (model := files.model(row["thread"]))
        ]

    async def tell_owner(self) -> None:
        """Tell the owner of the chats whose model has gone missing since last told.

        A chat counts as told once the notice was kept or sent. Never raises.
        """
        # A reload has applied everything by now, and a boot must go on.
        try:
            await self._tell()
        except Exception:
            logger.exception("could not tell the owner of chats with a missing model")

    async def _tell(self) -> None:
        defaults = self._manager.defaults
        news: list[tuple[str, str, str]] = []
        for thread, model in await self.stored():
            key = json.dumps([thread, model])
            if defaults.own(model, thread) is not None:
                self._told.discard(key)  # it is back: gone again is news again
            elif key not in self._told:
                news.append((key, thread, model))
        if not news:
            return
        lines = "\n".join(
            f"- {json.dumps(thread)}: {json.dumps(model)}" for _, thread, model in news
        )
        text = (
            "[chief] These chats are set to a model that is no longer set up. They "
            f"run on the default, {defaults.model}, until it is back:\n{lines}"
        )
        # Not ``keep_notice``, which can't say that a notice got nowhere.
        kept = await self._dispatcher.post_notice(*self._owner, text)
        if not (kept or await self._dispatcher.send_notice(*self._owner, text)):
            return
        for key, _, _ in news:
            self._told.add(key)
