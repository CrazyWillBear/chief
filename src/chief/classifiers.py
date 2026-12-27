"""Classifiers: an internal label and score primitive over the model seam.

Definitions live in ``classifier_defs`` (markdown with YAML frontmatter).
``classify`` asks TypeSafe for a typed Choice when a key is configured, else
(or on its failure) runs a small model turn, matching one declared label
tolerant of case and whitespace, retrying twice more before raising
``ClassifierError``. It is internal only: there is no agent-facing
tool. Monitors and other core services call it directly.

``score`` is the graded sibling: a 0-1 number from a TypeSafe Noul question, so
callers can tier on strength rather than a yes/no. Its LLM fallback maps the
label to a score: the definition's optional ``scores`` frontmatter mapping, else
the first declared label is 1.0 and every other label 0.0.

``check`` asks every check a definition declares (``classifier_checks``) at once
and returns the ones that trip, with the scores.
"""

import logging
from collections.abc import Callable

from chief.classifier_checks import (
    Check,
    Checked,
    fallback_prompt,
    match_checks,
    score_checks,
)
from chief.classifier_defs import (
    ClassifierDef,
    ClassifierError,
    ClassifierRegistry,
    validate,
)
from chief.provider.base import Completion, Provider
from chief.typesafe import Asker, TypeSafeError, choice, noul

__all__ = [
    "Check",
    "Checked",
    "Classifier",
    "ClassifierDef",
    "ClassifierError",
    "ClassifierRegistry",
    "validate",
]

logger = logging.getLogger(__name__)


class Classifier:
    """Runs a named classifier definition against text, returning one label."""

    def __init__(
        self,
        provider: Provider,
        registry: ClassifierRegistry,
        default_model: str | Callable[[], str],
        *,
        typesafe: Asker | None = None,
    ) -> None:
        """Create a classifier over the model seam.

        Args:
            provider: Runs the fallback model turns.
            registry: Source of classifier definitions.
            default_model: Model used when neither the call nor the definition
                names one. A callable is read on each call, so a live change to
                the default reaches later calls.
            typesafe: TypeSafe client tried first when set.
        """
        self._provider = provider
        self._registry = registry
        if isinstance(default_model, str):
            pinned = default_model
            self._default_model: Callable[[], str] = lambda: pinned
        else:
            self._default_model = default_model
        self.typesafe = typesafe

    async def classify(
        self,
        name: str,
        text: str,
        *,
        model: str | None = None,
        typesafe: bool = True,
    ) -> str:
        """Classify text into one of the definition's declared labels.

        TypeSafe answers first when configured (a typed Choice, no free-text
        parse); on its failure, or with ``typesafe=False``, a model turn runs,
        retried up to three times in all.

        Args:
            name: Which classifier definition to run.
            text: The text to classify.
            model: Model for the fallback turn; else the definition's, else the
                default.
            typesafe: False skips TypeSafe and goes straight to the model.

        Returns:
            One of the definition's declared labels.

        Raises:
            ClassifierError: If no classifier has that name, or the model never
                returns a valid label.
        """
        definition = self._registry.get(name)
        if definition is None:
            raise ClassifierError(f"no classifier named '{name}'")
        if typesafe and self.typesafe is not None:
            try:
                return await _typesafe_label(self.typesafe, definition, text)
            except TypeSafeError as exc:
                logger.warning(
                    "classifier %s: TypeSafe failed (%s); LLM path", name, exc
                )
        return await self._llm_label(definition, text, model)

    async def score(
        self,
        name: str,
        text: str,
        *,
        model: str | None = None,
        typesafe: bool = True,
    ) -> float:
        """Grade text on a 0-1 scale using the definition's prompt as the question.

        TypeSafe answers first as a Noul score. On its failure, or with
        ``typesafe=False``, the model path picks a label, mapped through
        ``ClassifierDef.score_of`` (declared ``scores``, else first label 1.0
        and the rest 0.0).

        Args:
            name: Which classifier definition to run.
            text: The text to grade.
            model: Model for the fallback turn; else the definition's, else the
                default.
            typesafe: False skips TypeSafe and goes straight to the model.

        Returns:
            A score from 0.0 to 1.0.

        Raises:
            ClassifierError: If no classifier has that name, or the fallback
                never returns a valid label.
        """
        definition = self._registry.get(name)
        if definition is None:
            raise ClassifierError(f"no classifier named '{name}'")
        if typesafe and self.typesafe is not None:
            try:
                return await _typesafe_score(self.typesafe, definition, text)
            except TypeSafeError as exc:
                logger.warning(
                    "classifier %s: TypeSafe failed (%s); LLM path", name, exc
                )
        return definition.score_of(await self._llm_label(definition, text, model))

    async def check(self, name: str, text: str, *, model: str | None = None) -> Checked:
        """Ask every check a definition declares; say which ones trip.

        TypeSafe scores them all in one request, each against its own
        threshold. Without it, or on its failure, a model turn names them.

        Args:
            name: Which classifier definition to run.
            text: The text to judge.
            model: Model for the fallback turn; else the definition's, else the
                default.

        Returns:
            The checks asked, those that tripped, and TypeSafe's scores.

        Raises:
            ClassifierError: If no classifier has that name, it declares no
                usable checks, or the fallback never names them properly.
        """
        definition = self._registry.get(name)
        if definition is None or not definition.checks:
            raise ClassifierError(f"no classifier named '{name}' with usable checks")
        checks = definition.checks
        if self.typesafe is not None:
            try:
                scores = await score_checks(
                    self.typesafe, definition.prompt, checks, text, name
                )
                tripped = tuple(c for c in checks if scores[c.name] >= c.threshold)
                return Checked(checks, tripped, scores)
            except TypeSafeError as exc:
                logger.warning(
                    "classifier %s: TypeSafe failed (%s); LLM path", name, exc
                )
        named = await self._ask_model(
            definition,
            fallback_prompt(definition.prompt, checks),
            text,
            model,
            lambda reply: match_checks(reply, checks),
        )
        return Checked(checks, named)

    async def _llm_label(
        self, definition: ClassifierDef, text: str, model: str | None
    ) -> str:
        system = (
            f"{definition.prompt}\n\nRespond with exactly one of these labels "
            "and nothing else:\n" + "\n".join(definition.labels)
        )
        return await self._ask_model(
            definition,
            system,
            text,
            model,
            lambda reply: _match_label(reply, definition.labels),
        )

    async def _ask_model[T](
        self,
        definition: ClassifierDef,
        system: str,
        text: str,
        model: str | None,
        parse: Callable[[str], T | None],
    ) -> T:
        """Run a model turn until ``parse`` reads its reply, three at most."""
        model = model or definition.model or self._default_model()
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ]
        for _ in range(3):
            reply = ""
            async for item in self._provider.stream(
                model=model, messages=messages, tools=[]
            ):
                if isinstance(item, Completion):
                    reply = item.text
            if (answer := parse(reply)) is not None:
                return answer
        raise ClassifierError(f"classifier '{definition.name}' gave no valid answer")

    def definition(self, name: str) -> ClassifierDef | None:
        """Look up a definition by name.

        Args:
            name: The classifier's name.

        Returns:
            The definition, or None when no file declares that name.
        """
        return self._registry.get(name)


async def _typesafe_label(client: Asker, definition: ClassifierDef, text: str) -> str:
    answers = await client.ask(
        {"text": text},
        {"label": choice(definition.prompt, definition.labels)},
        spend_key=f"classifier:{definition.name}",
    )
    label = _match_label(answers["label"].choice or "", definition.labels)
    if label is None:
        raise TypeSafeError(f"undeclared label for '{definition.name}'")
    return label


async def _typesafe_score(client: Asker, definition: ClassifierDef, text: str) -> float:
    answers = await client.ask(
        {"text": text},
        {"score": noul(definition.prompt)},
        spend_key=f"classifier:{definition.name}",
    )
    answer = answers.get("score")
    if answer is None or answer.type != "noul" or answer.noul is None:
        raise TypeSafeError(f"score answer for '{definition.name}' not a noul")
    return answer.noul


def _match_label(reply: str, labels: tuple[str, ...]) -> str | None:
    norm = reply.strip().upper()
    for label in labels:
        if norm == label.upper():
            return label
    for label in sorted(labels, key=len, reverse=True):
        if norm.startswith(label.upper()):
            return label
    return None
