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
from collections.abc import Mapping, Set
from typing import Protocol

from chief.config import AliasSpec


class UnknownModelError(ValueError):
    """Raised for a model name that could not route anywhere."""


# vendor/model: text on both sides of the first slash, no whitespace.
_BACKEND_ID = re.compile(r"[^\s/]+/[^\s]*[^\s/]")


class NameStore(Protocol):
    """A set of names that is added to; a plain set, or one kept on disk."""

    def add(self, name: str) -> None:
        """Take ``name`` in."""

    def __contains__(self, name: object) -> bool:
        """Whether ``name`` is in it."""


class ModelNames:
    """The aliases there are, and those there have been.

    A stored model is missing once it was an alias and no longer is. Any other
    name, a provider's own model id above all, never is.
    """

    def __init__(self, known: NameStore | None = None) -> None:
        """Start with no alias.

        Args:
            known: Keeps every name that has been an alias.
        """
        #: The aliases there are now; one set, shared by all who take a model name.
        self.aliases: set[str] = set()
        self._known: NameStore = set() if known is None else known

    def update(self, table: Mapping[str, AliasSpec]) -> None:
        """Take ``table`` as the aliases there are.

        Args:
            table: The alias settings config.yaml gives.
        """
        self.aliases.clear()
        self.aliases.update(table)
        for name, alias in table.items():
            if alias.renames(name):
                self._known.add(name)

    def missing(self, name: str) -> bool:
        """Whether ``name`` was an alias and is one no longer."""
        return name in self._known and name not in self.aliases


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
