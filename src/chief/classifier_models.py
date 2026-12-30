"""Which model answers a classifier, and which one steps in when it fails.

``jev`` is a model name like any other here: TypeSafe answers it, every other
name goes to the provider. The order is written down in docs/CONFIG.md.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from chief.classifier_defs import ClassifierDef

#: The model name TypeSafe answers.
JEV = "jev"
#: The injection screen's classifier.
SCREEN_CLASSIFIER = "injection-screen"

# Roles from before ``classifier_backup``, each the backup of one classifier.
_OLD_BACKUPS = {"tool-approval": "approval", SCREEN_CLASSIFIER: "screen_fallback"}


@dataclass(frozen=True)
class ClassifierModels:
    """The configured models of every classifier.

    Attributes:
        roles: The ``models`` block, by role.
        own: Each classifier's own model from the ``classifiers`` block, by name.
    """

    roles: Mapping[str, str] = field(default_factory=dict)
    own: Mapping[str, str] = field(default_factory=dict)

    def first(self, definition: ClassifierDef) -> str | None:
        """Pick the model that is asked first.

        Args:
            definition: The classifier's definition.

        Returns:
            The config's model for it, else its file's, else ``models.classifier``;
            None when none of them is set.
        """
        return (
            self.own.get(definition.name)
            or definition.model
            or self.roles.get("classifier")
        )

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
            or self.roles.get(_OLD_BACKUPS.get(name, ""))
            or self.roles.get("default_classifier")
        )
