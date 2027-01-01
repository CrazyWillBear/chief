"""Reads and changes the default model and effort, for the commands and the page.

A change is written to config.yaml first, then made live, so one that can't be
saved changes nothing. Which effort counts when: ``chief.agent.model_defaults``.
"""

from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import Literal, NamedTuple

from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.config import OFF, AliasSpec, ConfigError, merge_config
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT, MEDIUM

_ONE_WORD = (
    "an effort is one word, such as low, medium, high, xhigh or max; off sends "
    "none, and default clears it"
)


#: Where a chat's effort comes from: its own, the default one, its alias, or medium.
EffortSource = Literal["chat", "default", "config", "built-in"]


class ChatChoice(NamedTuple):
    """A chat's own model and effort, and the model that makes it run on."""

    own_model: str | None
    model: str
    own_effort: str | None


@dataclass(frozen=True)
class Followers:
    """How many chats there are, and how many follow each default."""

    chats: int
    model: int
    effort: int


class ModelSettings:
    """The default model and effort, and what a chat's own settings make of them."""

    def __init__(
        self,
        manager: SessionManager,
        names: Set[str],
        aliases: Mapping[str, AliasSpec],
    ) -> None:
        """Bind to the manager that holds the live defaults.

        Args:
            manager: Holds the defaults and knows the chats.
            names: Aliases accepted as a model besides full model names.
            aliases: Each model's live alias settings (the sampling policy keeps
                them current).
        """
        self._manager = manager
        self.names = names
        self._aliases = aliases

    def save_model(self, name: str) -> str | None:
        """Make a model the default, in config.yaml and live.

        Args:
            name: The model as the owner typed it.

        Returns:
            Why nothing changed, or None once it is the default.
        """
        try:
            name = validate_model_name(
                name, aliases=self.names, default_model=self._manager.default_model
            )
            merge_config({"models": {"default": name}})
        except (UnknownModelError, ConfigError, OSError) as exc:
            return str(exc)
        self._manager.set_default_model(name)
        return None

    def save_effort(self, level: str) -> str | None:
        """Set the default effort, in config.yaml and live.

        Args:
            level: The level, or ``default`` to clear it.

        Returns:
            Why nothing changed, or None once it counts.
        """
        words = level.split()
        if len(words) != 1:
            return _ONE_WORD
        saved = None if words == [DEFAULT] else words[0]
        try:
            merge_config({"models": {"default_effort": saved}})
        except (ConfigError, OSError) as exc:
            return str(exc)
        self._manager.set_default_effort(saved)
        return None

    def chat(self, thread: str, session: Session | None) -> ChatChoice:
        """Read what a chat has chosen.

        Args:
            thread: The chat.
            session: Its session, if loaded: it goes by what it holds, as a hand
                edit of its file reaches it later.
        """
        files = self._manager.files
        stored = session.model_override if session else files.model(thread)
        own = self._manager.defaults.own(stored, thread)
        effort = session.effort if session else files.effort(thread)
        return ChatChoice(own, own or self._manager.default_model, effort)

    def effort(self, own: str | None, model: str) -> tuple[str, EffortSource]:
        """Pick the effort a chat runs on.

        Args:
            own: The chat's own effort, if it has one.
            model: The model the chat runs on.

        Returns:
            The level and where it comes from. It is what is asked for: a model
            that :meth:`takes_effort` denies is sent none.
        """
        if own:
            return own, "chat"
        if default := self._manager.defaults.effort_for(model):
            return default, "default"
        alias = self._aliases.get(model)
        if alias and alias.effort and self.takes_effort(model):
            return alias.effort, "config"
        return MEDIUM, "built-in"

    def takes_effort(self, model: str) -> bool:
        """Whether a model is sent an effort: not if its alias has ``effort: off``.

        Args:
            model: The model name a chat uses.
        """
        alias = self._aliases.get(model)
        return alias is None or alias.effort != OFF

    async def followers(self) -> Followers:
        """Count the chats without a model of their own, and those on the default pair.

        Returns:
            The counts; finished sessions are left out.
        """
        default, files = self._manager.default_model, self._manager.files
        rows = await self._manager.list_sessions()
        return Followers(
            chats=len(rows),
            model=sum(row["model"] is None for row in rows),
            effort=sum(
                row["model"] in (None, default) and files.effort(row["thread"]) is None
                for row in rows
            ),
        )
