"""Model-name validation shared by the ``/model`` command and ``switch_model``.

Both entry points used to record whatever string they were handed. The router
(:mod:`chief.provider.router`) sends any non-alias name to the *default*
backend unchanged, so a bare typo like ``sonnet`` reached OpenRouter as a model
id and every later turn in that thread failed with HTTP 400 — the override is
persisted, so the thread stayed wedged until someone set a valid model again.

A name is accepted when it is a configured alias, the default model, or looks
like a backend-qualified id (``vendor/model``). That last shape is what the
default backend actually accepts; a bare unknown word never resolves anywhere,
so rejecting it up front costs nothing and turns a wedged thread into a typo
message.
"""

import re
from collections.abc import Iterable, Iterator, Mapping, Set
from typing import Protocol

from chief.classifier_models import JEV
from chief.config import AliasSpec


class UnknownModelError(ValueError):
    """Raised for a model name that could not route anywhere."""


# vendor/model: text on both sides of the first slash, no whitespace.
_BACKEND_ID = re.compile(r"[^\s/]+/[^\s]*[^\s/]")


class NameStore(Protocol):
    """A set of names; a plain set, or one kept on disk."""

    def add(self, name: str) -> None:
        """Take ``name`` in."""

    def discard(self, name: str) -> None:
        """Forget ``name``."""

    def __contains__(self, name: object) -> bool:
        """Whether ``name`` is in it."""

    def __iter__(self) -> Iterator[str]:
        """Each name in it."""


class ModelNames:
    """The aliases there are, those there have been, and the profiles there have been.

    A stored choice is missing once it was an alias and no longer is, until its
    chat chooses it again. Any other name, ``jev`` or a provider's own model id,
    never is.
    """

    def __init__(
        self,
        known: NameStore | None = None,
        chosen: NameStore | None = None,
        profiles: NameStore | None = None,
    ) -> None:
        """Start with no alias.

        Args:
            known: Keeps every name that has been an alias.
            chosen: Keeps which chats chose a removed one as written since.
            profiles: Keeps every name that has been a model profile.
        """
        #: The aliases there are now; one set, shared by all who take a model name.
        self.aliases: set[str] = set()
        self._known: NameStore = set() if known is None else known
        # One "<name>\n<thread>" each.
        self._chosen: NameStore = set() if chosen is None else chosen
        self._profiles: NameStore = set() if profiles is None else profiles

    def update(self, table: Mapping[str, AliasSpec]) -> None:
        """Take ``table`` as the aliases there are.

        Args:
            table: The alias settings config.yaml gives.
        """
        self.aliases.clear()
        self.aliases.update(table)
        renamed = {name for name, alias in table.items() if alias.renames(name)}
        for name in renamed:
            self._known.add(name)
        # An alias again: once it goes, every chat on it falls back again.
        for choice in [c for c in self._chosen if c.partition("\n")[0] in renamed]:
            self._chosen.discard(choice)

    def missing(self, name: str, thread: str | None = None) -> bool:
        """Whether ``name`` was an alias and is one no longer.

        Args:
            name: A model.
            thread: The chat that stores it, if one does: not missing there once
                that chat chose it as written.
        """
        if name == JEV or name in self.aliases or name not in self._known:
            return False
        return thread is None or f"{name}\n{thread}" not in self._chosen

    def see_profiles(self, names: Iterable[str]) -> None:
        """Remember ``names`` as model profiles, to tell one deleted from a model.

        Args:
            names: The profiles there are now.
        """
        for name in names:
            self._profiles.add(name)

    def was_profile(self, name: str) -> bool:
        """Whether ``name`` has been a model profile."""
        return name in self._profiles

    def lost(self, name: str) -> bool:
        """Whether a model that config or a file names now can't run.

        One that a backend takes by that name runs there.
        """
        return self.missing(name) and not _BACKEND_ID.fullmatch(name)

    def choose(self, name: str, thread: str) -> None:
        """Take ``name``, just chosen for ``thread``, as written there.

        Args:
            name: A model someone chose by this name.
            thread: The chat it was chosen for.
        """
        if self.missing(name):
            self._chosen.add(f"{name}\n{thread}")


def validate_model_name(model: str, *, aliases: Set[str], default_model: str) -> str:
    """Check that ``model`` could route to a backend.

    Args:
        model: The name the owner typed.
        aliases: The configured ``provider_aliases`` keys.
        default_model: The default backend's model id.

    Returns:
        The name, stripped of surrounding whitespace.

    Raises:
        UnknownModelError: If the name is empty or matches nothing.
    """
    name = model.strip()
    if not name:
        raise UnknownModelError("model name is empty")
    if name in aliases or name == default_model or _BACKEND_ID.fullmatch(name):
        return name
    known = ", ".join(sorted(aliases | {default_model})) or "(none configured)"
    raise UnknownModelError(
        f"unknown model {name!r} — it is not a configured alias and has no "
        f"'vendor/model' prefix, so no backend would accept it. "
        f"Known names: {known}."
    )
