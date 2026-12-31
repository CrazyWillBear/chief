"""The live default model and the effort that goes with it (``models.default*``).

An effort is picked in this order: the chat's own (for a subagent, its spawn's or
its file's); then the default effort, if it runs on the default model; then the
alias's; then medium. The first two are asked for here, and
:mod:`chief.provider.sampling` adds the rest. An alias's ``effort: off`` beats all.
"""

from dataclasses import dataclass

from chief.provider.sampling import MEDIUM


@dataclass
class ModelDefaults:
    """What a chat with no model or effort of its own runs on; read on every turn.

    Attributes:
        model: The default model.
        effort: The effort of what runs on that model; None leaves it to the alias.
    """

    model: str
    effort: str | None = None

    def effort_for(self, model: str) -> str | None:
        """Return the default effort if ``model`` is the default one, else None.

        Args:
            model: The model a call is about to run on.
        """
        return self.effort if model == self.model else None

    def refused(self, model: str, level: str) -> bool:
        """Go on at medium if a provider refused the default effort.

        Only live, as an alias's refused level is: config.yaml keeps what was set.

        Args:
            model: The model that refused.
            level: The level it refused.

        Returns:
            Whether that was the default effort, which is now medium.
        """
        # Keeping it would cost every later turn a refused call.
        if self.effort_for(model) != level:
            return False
        self.effort = MEDIUM
        return True
