"""The live default model and the effort that goes with it (``models.default*``).

An effort is picked in this order: the chat's own (for a subagent, its spawn's or
its file's); then the default effort, if it runs on the default model; then the
alias's; then medium. The first two are asked for here, and
:mod:`chief.provider.sampling` adds the rest. An alias's ``effort: off`` beats all.
"""

from dataclasses import dataclass, field

from chief.provider.sampling import MEDIUM


@dataclass
class ModelDefaults:
    """What a chat with no model or effort of its own runs on; read on every turn.

    Attributes:
        model: The default model.
        effort: The effort set for what runs on that model; None leaves it to the
            alias. :meth:`effort_for` says what is asked for.
    """

    model: str
    effort: str | None = None
    # The (model, level) pairs a provider refused since the effort was last set.
    _refused: set[tuple[str, str]] = field(default_factory=set)

    def effort_for(self, model: str) -> str | None:
        """Return the default effort if ``model`` is the default one, else None.

        Args:
            model: The model a call is about to run on.

        Returns:
            The effort to ask for: medium once ``model`` has refused the one set.
        """
        if model != self.model or self.effort is None:
            return None
        return MEDIUM if (model, self.effort) in self._refused else self.effort

    def set_effort(self, level: str | None) -> None:
        """Change the live default effort, and try it even where it was refused.

        Args:
            level: The new default, or None to leave it to the aliases.
        """
        self.effort = level
        self._refused.clear()

    def refused(self, model: str, level: str) -> bool:
        """Go on at medium on ``model`` if its provider refused the default effort.

        Only live, as an alias's refused level is, and only for that model: the
        default stays as it was set, here and in config.yaml.

        Args:
            model: The model that refused.
            level: The level it refused.

        Returns:
            Whether that was the default effort, not known to be refused before.
        """
        # Asking again would cost every later turn a refused call.
        if self.effort_for(model) != level:
            return False
        self._refused.add((model, level))
        return True
