"""Reads and changes the default profile, for the commands and the page.

A change is written to config.yaml first, then made live, so one that can't be
saved changes nothing. Which value counts when: ``chief.agent.model_defaults``.
"""

import logging
from collections.abc import Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

import yaml

from chief.agent.manager import SessionManager
from chief.agent.model_defaults import ModelDefaults
from chief.agent.session import Session
from chief.autocompact_command import limit_text, lower_default_limit
from chief.config import (
    FIRST_PROFILE,
    OFF,
    AliasSpec,
    ConfigError,
    ProfileSpec,
    load_config,
    load_raw,
    save_default_profile,
)
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT, MEDIUM

logger = logging.getLogger(__name__)

_ONE_WORD = (
    "an effort is one word, such as low, medium, high, xhigh or max; off sends "
    "none, and default clears it"
)


#: Where a chat's effort comes from: itself, its profile, the default profile, its
#: model's alias, or medium.
EffortSource = Literal["chat", "profile", "default", "config", "built-in"]


class ChatChoice(NamedTuple):
    """A chat's own model, effort and profile, and the model it runs on."""

    own_model: str | None
    model: str
    own_effort: str | None
    profile: str | None


@dataclass(frozen=True)
class Followers:
    """How many chats there are, and how many follow each default."""

    chats: int
    model: int
    effort: int


def profile_fields(defaults: ModelDefaults, stored: str | None) -> dict[str, Any]:
    """What the page's profile picker shows of a chat, in its panel and at its box.

    Args:
        defaults: The live profiles.
        stored: The profile the chat picked, if one; a gone one counts as none.

    Returns:
        The chat's profile (None follows the default), the choices, and the effort
        and limit of the profile it is on.
    """
    spec = defaults.profiles[defaults.profile_of(stored)]
    return {
        "profile": stored if stored in defaults.profiles else None,
        "profiles": list(defaults.profiles),
        "default_profile": defaults.default,
        "profile_effort": spec.effort,
        "profile_limit": limit_text(spec.autocompact) if spec.autocompact else None,
    }


class ModelSettings:
    """The default profile, and what a chat's own settings make of the profiles."""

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

    async def save_model(self, name: str) -> tuple[str | None, str]:
        """Make a profile the default, or give the default profile a model.

        Args:
            name: A profile or a model, as the owner typed it.

        Returns:
            Why nothing changed, or None once it counts; and a warning when the
            new model can't take the profile's compaction limit.
        """
        name = name.strip()
        try:
            if name in self._manager.defaults.profiles:
                self._manager.make_default_profile(name)
                return None, ""
            name = validate_model_name(
                name, aliases=self.names, default_model=self._manager.default_model
            )
            self._manager.change_default_profile(model=name)
        except (UnknownModelError, ConfigError, OSError) as exc:
            return str(exc), ""
        return None, await lower_default_limit(self._manager)

    def save_effort(self, level: str) -> str | None:
        """Set the default profile's effort, in config.yaml and live.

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
            self._manager.change_default_profile(effort=saved)
        except (ConfigError, OSError) as exc:
            return str(exc)
        return None

    def chat(self, thread: str, session: Session | None) -> ChatChoice:
        """Read what a chat has chosen.

        Args:
            thread: The chat.
            session: Its session, if loaded: it goes by what it holds, as a hand
                edit of its file reaches it later.
        """
        files, defaults = self._manager.files, self._manager.defaults
        stored = session.model_override if session else files.model(thread)
        profile = session.profile if session else files.profile(thread)
        own = defaults.own(stored, thread)
        effort = session.effort if session else files.effort(thread)
        model = own or defaults.inherited_model(profile)
        return ChatChoice(own, model, effort, profile)

    def effort(
        self, own: str | None, model: str, profile: str | None = None
    ) -> tuple[str, EffortSource]:
        """Pick the effort a chat runs on.

        Args:
            own: The chat's own effort, if it has one.
            model: The model the chat runs on.
            profile: The profile it picked, if one.

        Returns:
            The level and where it comes from. It is what is asked for: a model
            that :meth:`takes_effort` denies is sent none.
        """
        if own:
            return own, "chat"
        defaults = self._manager.defaults
        if level := defaults.inherited_effort(model, profile):
            picked = defaults.profile_of(profile)
            if picked != defaults.default and defaults.profiles[picked].effort:
                return level, "profile"
            return level, "default"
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
        """Count the chats on the default model, and those that take its effort.

        Returns:
            The counts; finished sessions are left out.
        """
        defaults, files = self._manager.defaults, self._manager.files
        rows = await self._manager.list_sessions()
        model = effort = 0
        for row in rows:
            thread = row["thread"]
            stored = files.profile(thread)
            on_default = defaults.profile_of(stored) == defaults.default
            model += on_default and row["model"] is None
            if files.effort(thread) is not None:
                continue
            # As ``ModelDefaults.inherited_effort`` hands it out.
            if stored in defaults.profiles:
                effort += on_default or not defaults.profiles[stored].effort
            else:
                effort += row["model"] in (None, defaults.model)
        return Followers(chats=len(rows), model=model, effort=effort)


def apply_profiles(
    manager: SessionManager,
    path: Path = Path("config.yaml"),
    *,
    keep_refused: bool = False,
) -> None:
    """Make the profiles config.yaml has the live ones.

    Args:
        manager: Holds the live profiles.
        path: The config file, which loads.
        keep_refused: Whether efforts a provider refused stay refused.
    """
    config = load_config(path)
    manager.set_profiles(
        *config.profiles(), config.profile_notices, keep_refused=keep_refused
    )


def upgrade_profiles(manager: SessionManager, path: Path = Path("config.yaml")) -> None:
    """On the first start with profiles, make one of what the old keys set.

    It becomes the default one, so each chat goes on as before. A file that has
    ``model_profiles`` is left alone; one that can't be written is logged, and its
    old keys stay in use.

    Args:
        manager: Holds the live profiles.
        path: The config file.
    """
    try:
        if not path.exists() or "model_profiles" in load_raw(path):
            return
        config = load_config(path)
        spec = ProfileSpec(
            config.default_model,
            config.default_effort,
            config.unprofiled_limit,
        )
        # A profile can't have a model's name.
        name = FIRST_PROFILE
        while name == spec.model or name in config.provider_aliases:
            name += " profile"
        save_default_profile(name, spec, (), path)
        apply_profiles(manager, path)
    except (ConfigError, yaml.YAMLError, OSError):
        logger.exception("could not write the model profile; the old keys stay in use")
