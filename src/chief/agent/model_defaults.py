"""Which model, effort and compaction limit a chat runs on.

Each comes from the chat's own value, else its profile, else the default profile
(``model_profiles``). A chat that picked no profile, on a model that is not the
default one, is on a one-off model and takes no profile's effort. For a subagent
the chat's own effort is its spawn's or its file's.

:mod:`chief.provider.sampling` adds the rest of the effort order, the model's
alias and then medium, and an alias's ``effort: off`` beats all.
"""

from collections.abc import Set
from dataclasses import dataclass, field

from chief.config import ProfileSpec
from chief.provider.model_names import (
    ModelNames,
    UnknownModelError,
    validate_model_name,
)
from chief.provider.sampling import MEDIUM


@dataclass
class ModelDefaults:
    """The profiles, and what a chat gets from them; read on every turn.

    Attributes:
        profiles: Each profile by name.
        default: The name of the default one.
        downgrade: The model used once the budget is spent, if any.
        names: Tells a stored model that is missing.
        notices: What was wrong with the profiles in config.yaml.
    """

    profiles: dict[str, ProfileSpec]
    default: str
    downgrade: str | None = None
    names: ModelNames = field(default_factory=ModelNames)
    notices: tuple[str, ...] = ()
    # The (model, level) pairs a provider refused since the profiles were set.
    _refused: set[tuple[str, str]] = field(default_factory=set)

    def __post_init__(self) -> None:
        """Remember the profiles there are at the start."""
        self.names.see_profiles(self.profiles)

    @property
    def spec(self) -> ProfileSpec:
        """The default profile."""
        return self.profiles[self.default]

    @property
    def model(self) -> str:
        """The default profile's model."""
        return self.spec.model

    @property
    def effort(self) -> str | None:
        """The default profile's effort; None leaves it to the model's alias."""
        return self.spec.effort

    def set(
        self,
        profiles: dict[str, ProfileSpec],
        default: str,
        notices: tuple[str, ...] = (),
        *,
        keep_refused: bool = False,
    ) -> None:
        """Change the live profiles, and try an effort even where it was refused.

        Args:
            profiles: Each profile by name.
            default: The name of the default one.
            notices: What was wrong with them.
            keep_refused: Whether a refused effort stays refused instead.
        """
        self.profiles, self.default = dict(profiles), default
        self.notices = notices
        self.names.see_profiles(self.profiles)
        if not keep_refused:
            self._refused.clear()

    def own(self, stored: str | None, thread: str) -> str | None:
        """Return a stored choice that can run.

        Args:
            stored: The model chosen for a chat, if one was.
            thread: That chat.

        Returns:
            It, or None when there is none or it is missing: the profile's then.
        """
        if stored is None or (
            stored != self.model and self.names.missing(stored, thread)
        ):
            return None
        return stored

    def configured(self, name: str | None) -> str | None:
        """Return a model that config or a file names, if it can run.

        Args:
            name: The model named, if one is.

        Returns:
            It, or None when there is none or no backend takes it.
        """
        if name is None or (name != self.model and self.names.lost(name)):
            return None
        return name

    def check_name(self, name: str, aliases: Set[str]) -> str:
        """Check a name given for a new chat or run: a profile's or a model's.

        Args:
            name: The name given.
            aliases: The configured model aliases.

        Returns:
            The name, stripped of surrounding whitespace.

        Raises:
            UnknownModelError: If it is neither; it says which names there are.
        """
        if name.strip() in self.profiles:
            return name.strip()
        try:
            return validate_model_name(name, aliases=aliases, default_model=self.model)
        except UnknownModelError as exc:
            profiles = ", ".join(self.profiles)
            raise UnknownModelError(f"{exc} Profiles: {profiles}.") from exc

    def describe_profiles(self) -> str:
        """The line a tool's description gives for the profiles it can be given."""
        names = ", ".join(self.profiles)
        return f"Model profiles, which `model` may name: {names}."

    def subagent_model(self, named: str | None) -> str | None:
        """Return the model for a run whose spawn or agent file names one.

        A model is sent as written: only a name that has been a profile, or an
        alias, can be gone.

        Args:
            named: A profile or a model, if one is named.

        Returns:
            Its model; None when there is none, or it is no longer either.
        """
        if named is None:
            return None
        if named in self.profiles:
            return self.inherited_model(named)
        if named not in self.names.aliases and self.names.was_profile(named):
            return None
        return self.configured(named)

    def over_budget_model(self) -> str | None:
        """Return the model for a spent budget; None to refuse the turn."""
        return self.configured(self.downgrade)

    def profile_of(self, stored: str | None) -> str:
        """Name the profile a chat is on.

        Args:
            stored: The profile the chat picked, if one.

        Returns:
            It, or the default one's name when it picked none or that is gone.
        """
        return stored if stored in self.profiles else self.default

    def inherited_model(self, stored: str | None) -> str:
        """Return the model of a chat with none of its own.

        Args:
            stored: The profile the chat picked, if one.
        """
        spec = self.profiles[self.profile_of(stored)]
        return self.configured(spec.model) or self.model

    def lost_model(self, stored: str | None) -> str | None:
        """Name the model of a chat's profile if it can't run, so another does.

        Args:
            stored: The profile the chat picked, if one.
        """
        model = self.profiles[self.profile_of(stored)].model
        return None if self.configured(model) else model

    def model_of(self, thread: str, profile: str | None, own: str | None) -> str:
        """Return the model a chat runs on.

        Args:
            thread: The chat.
            profile: The profile it picked, if one.
            own: The model chosen in it, if one.
        """
        return self.own(own, thread) or self.inherited_model(profile)

    def inherited_effort(self, model: str, profile: str | None) -> str | None:
        """Return the level the profiles give a chat with none of its own.

        Args:
            model: The chat's model.
            profile: The profile it picked, if one.

        Returns:
            The effort to ask for, None to leave it to the alias: medium once
            ``model`` has refused the one set.
        """
        if profile in self.profiles:
            level = self.profiles[profile].effort or self.effort
        elif model == self.model:
            level = self.effort
        else:
            return None
        return MEDIUM if level and (model, level) in self._refused else level

    def effort_for(self, model: str) -> str | None:
        """Return the default effort if ``model`` is the default one, else None.

        For a call that is on no chat's profile: a subagent's, or a downgraded one.

        Args:
            model: The model a call is about to run on.
        """
        return self.inherited_effort(model, None)

    def limit_of(
        self, profile: str | None, own: int | float | None
    ) -> int | float | None:
        """Return a chat's compaction limit where it is not the default profile's.

        Args:
            profile: The profile the chat picked, if one.
            own: The limit set in the chat, if one.

        Returns:
            Tokens or a share of the window, or None for the default's.
        """
        if own is not None:
            return own
        spec = self.profiles.get(profile or "")
        return (spec.autocompact or None) if spec else None

    def refused(self, model: str, level: str, profile: str | None = None) -> bool:
        """Go on at medium on ``model`` if its provider refused a profile's effort.

        Only live, as an alias's refused level is, and only for that model: the
        profile stays as it was set, here and in config.yaml.

        Args:
            model: The model that refused.
            level: The level it refused.
            profile: The profile the chat picked, if one.

        Returns:
            Whether that was a profile's effort, not known to be refused before.
        """
        # Asking again would cost every later turn a refused call.
        if self.inherited_effort(model, profile) != level:
            return False
        self._refused.add((model, level))
        return True
