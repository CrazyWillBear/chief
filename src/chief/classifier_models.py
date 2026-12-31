"""Which model answers a classifier, and which one steps in when it fails.

``jev`` is a model name like any other here: TypeSafe answers it, every other
name goes to the provider. The order is written down in docs/CONFIG.md.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from chief.classifier_defs import ClassifierDef
from chief.config import ClassifierSettings

#: The model name TypeSafe answers.
JEV = "jev"
#: The injection screen's classifier.
SCREEN_CLASSIFIER = "injection-screen"

# Roles from before ``classifier`` and ``classifier_backup``, by the one classifier
# whose file they beat.
_OLD_ROLES = {
    "tool-approval": ("approval",),
    SCREEN_CLASSIFIER: ("screen_fallback", "default_classifier"),
}


@dataclass(frozen=True)
class ClassifierModels:
    """The configured models of every classifier.

    Attributes:
        roles: The ``models`` block, by role.
        own: What the ``classifiers`` block sets for each classifier, by name.
    """

    roles: Mapping[str, str] = field(default_factory=dict)
    own: Mapping[str, ClassifierSettings] = field(default_factory=dict)

    def settings(self, name: str) -> ClassifierSettings:
        """Return what the config sets for one classifier.

        Args:
            name: The classifier's name.

        Returns:
            Its settings; empty when the config names none.
        """
        return self.own.get(name, ClassifierSettings())

    def first(self, definition: ClassifierDef, *, keyed: bool) -> str | None:
        """Pick the model that is asked first.

        Args:
            definition: The classifier's definition.
            keyed: Whether there is a TypeSafe key.

        Returns:
            The config's model for it, else its file's, else ``models.classifier``,
            else ``jev`` with a key; None when that leaves only the backup. Its old
            role beats its file while there is no key and neither
            ``models.classifier`` nor ``models.classifier_backup`` is set.
        """
        if own := self.settings(definition.name).model:
            return own
        role = self.roles.get("classifier")
        # A setup from before those two settings keeps the judge it had.
        if not (keyed or role or self.roles.get("classifier_backup")):
            if old := self._old(definition.name):
                return old
        return definition.model or role or (JEV if keyed else None)

    def backup(self, name: str) -> str | None:
        """Pick the model that steps in when the first one fails.

        Args:
            name: The classifier's name.

        Returns:
            ``models.classifier_backup``, else the classifier's old role, else
            ``models.default_classifier``; None when none of them is set.
        """
        return (
            self.roles.get("classifier_backup")
            or self._old(name)
            or self.roles.get("default_classifier")
        )

    def displaced(self, definition: ClassifierDef, *, keyed: bool) -> str | None:
        """Name the model that a file's ``model:`` keeps from answering.

        Args:
            definition: The classifier's definition.
            keyed: Whether there is a TypeSafe key.

        Returns:
            The model that would answer without that line; None when the line does
            not decide, changes nothing, or decided before ``models.classifier``
            existed and beats no such setting now.
        """
        model = definition.model
        if model is None or self.settings(definition.name).model is not None:
            return None
        if self.first(definition, keyed=keyed) != model or (model == JEV and not keyed):
            return None
        if not (keyed or self.roles.get("classifier") or self._old(definition.name)):
            return None
        other = self.first(replace(definition, model=None), keyed=keyed)
        if other is None or (other == JEV and not keyed):
            other = self.backup(definition.name) or self.roles.get("default")
        return None if other == model else other

    def _old(self, name: str) -> str | None:
        """Read the old role made for one classifier, if it is set."""
        roles = _OLD_ROLES.get(name, ())
        return next((m for role in roles if (m := self.roles.get(role))), None)
