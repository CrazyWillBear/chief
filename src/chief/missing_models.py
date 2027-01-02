"""Telling the owner, once each, of what chats or config name that can't be used.

A chat on a missing model or a gone profile runs on the default and keeps its
choice (``ModelDefaults``); a broken entry of ``model_profiles`` is left out.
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
        files = self._manager.files
        models: list[tuple[str, str]] = []
        for thread, model in await self.stored():
            key = json.dumps([thread, model])
            if defaults.own(model, thread) is not None:
                self._told.discard(key)  # it is back: gone again is news again
            elif key not in self._told:
                line = f"- {json.dumps(thread)}: {json.dumps(model)}"
                models.append((key, line))
        gone: list[tuple[str, str]] = []
        for row in await self._manager.list_sessions():
            thread = row["thread"]
            profile = files.profile(thread)
            # A chat with a model of its own does not use its profile's.
            if defaults.own(files.model(thread), thread) is None:
                name = defaults.profile_of(profile)
                model = defaults.profiles[name].model
                key = json.dumps(["profile model", thread, model])
                if defaults.lost_model(profile) is None:
                    self._told.discard(key)
                elif key not in self._told:
                    line = f"- {json.dumps(thread)}: {json.dumps(model)}"
                    models.append((key, f"{line}, from the profile {name}"))
            if profile is None:
                continue
            key = json.dumps(["profile", thread, profile])
            if profile in defaults.profiles:
                self._told.discard(key)
            elif key not in self._told:
                line = f"- {json.dumps(thread)}: {json.dumps(profile)}"
                gone.append((key, line))
        notices = {json.dumps({"notice": n}): f"- {n}" for n in defaults.notices}
        for key in self._told:
            if key.startswith('{"notice"') and key not in notices:
                self._told.discard(key)  # mended: broken again is news again
        wrong = [(k, line) for k, line in notices.items() if k not in self._told]
        sections = [
            (
                "These chats are set to a model that is no longer set up. They "
                f"run on the default, {defaults.model}, until it is back:",
                models,
            ),
            (
                "These chats are on a model profile that is gone. They run on the "
                f"default one, {defaults.default}, until it is back:",
                gone,
            ),
            ("config.yaml's model profiles need a look:", wrong),
        ]
        news = [
            "\n".join([head, *(line for _, line in found)])
            for head, found in sections
            if found
        ]
        if not news:
            return
        text = "[chief] " + "\n\n".join(news)
        # Not ``keep_notice``, which can't say that a notice got nowhere.
        kept = await self._dispatcher.post_notice(*self._owner, text)
        if not (kept or await self._dispatcher.send_notice(*self._owner, text)):
            return
        for _, found in sections:
            for key, _ in found:
                self._told.add(key)
