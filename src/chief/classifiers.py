"""Classifiers: an internal label and score primitive over the model seam.

Definitions live in ``classifier_defs`` (markdown with YAML frontmatter), and
``classifier_models`` says which model answers one and which steps in when that
fails. ``jev`` is TypeSafe, asked typed questions; any other model runs a small
turn. It is internal only: there is no agent-facing tool. Monitors and other core
services call it directly.

``classify`` picks one declared label, tolerant of case and whitespace, giving a
model three tries. ``score`` is the graded sibling: a 0-1 number, so callers can
tier on strength rather than a yes/no. A model other than ``jev`` picks a label,
which maps to a score: the definition's optional ``scores`` frontmatter mapping,
else the first declared label is 1.0 and every other label 0.0. ``check`` asks
every check a definition declares (``classifier_checks``) at once and returns the
ones that trip, with the scores. The config may hold a check to another threshold.

Each run leaves an audit row: the classifier, the model that answered and whether
it was the backup, never the text.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace

from chief.audit import AuditLog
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
from chief.classifier_models import JEV, ClassifierModels
from chief.config import ClassifierSettings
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
        models: ClassifierModels | None = None,
        audit: AuditLog | None = None,
        own_model: Callable[[str | None], str | None] = lambda model: model,
        timeout_s: float | None = None,
    ) -> None:
        """Create a classifier over the model seam.

        Args:
            provider: Runs the turns of every model but ``jev``.
            registry: Source of classifier definitions.
            default_model: The backup when none is configured. A callable is read
                on each call, so a live change to the default reaches later calls.
            typesafe: TypeSafe client that answers as ``jev``; None without a key.
            models: The configured models; None configures none.
            audit: Log each run is recorded in; never the text.
            own_model: Returns a configured model that can run, else None, which
                leaves it out.
            timeout_s: Seconds a model turn may take while another model is left
                to step in; None for no bound.
        """
        self._provider = provider
        self._registry = registry
        if isinstance(default_model, str):
            pinned = default_model
            self._default_model: Callable[[], str] = lambda: pinned
        else:
            self._default_model = default_model
        self.typesafe = typesafe
        self._models = models or ClassifierModels()
        self._audit = audit
        self._own_model = own_model
        self._timeout_s = timeout_s

    @property
    def models(self) -> ClassifierModels:
        """The models the next call is asked with."""
        return self._models

    def set_models(self, models: ClassifierModels) -> None:
        """Ask from now on with these models, without a restart.

        Args:
            models: The configured models, read as boot reads them.
        """
        self._models = models

    def settings(self, name: str) -> ClassifierSettings:
        """Return what the config sets for one classifier.

        Args:
            name: The classifier's name.

        Returns:
            Its model, threshold and check thresholds; empty when none are set.
        """
        return self._models.settings(name)

    async def classify(
        self,
        name: str,
        text: str,
        *,
        model: str | None = None,
        typesafe: bool = True,
    ) -> str:
        """Classify text into one of the definition's declared labels.

        Args:
            name: Which classifier definition to run.
            text: The text to classify.
            model: Backup model for this call; else the configured one.
            typesafe: False skips ``jev``, leaving the other models.

        Returns:
            One of the definition's declared labels.

        Raises:
            ClassifierError: If no classifier has that name, or no model gave a
                valid label.
        """
        definition = self._required(name)
        return await self.first_answer(
            definition,
            lambda client: _typesafe_label(client, definition, text),
            lambda asked, timeout_s: self.label(definition, text, asked, timeout_s),
            backup=model,
            typesafe=typesafe,
        )

    async def score(
        self,
        name: str,
        text: str,
        *,
        model: str | None = None,
        typesafe: bool = True,
    ) -> float:
        """Grade text on a 0-1 scale using the definition's prompt as the question.

        ``jev`` answers with a Noul score. Any other model picks a label, mapped
        through ``ClassifierDef.score_of`` (declared ``scores``, else first label
        1.0 and the rest 0.0).

        Args:
            name: Which classifier definition to run.
            text: The text to grade.
            model: Backup model for this call; else the configured one.
            typesafe: False skips ``jev``, leaving the other models.

        Returns:
            A score from 0.0 to 1.0.

        Raises:
            ClassifierError: If no classifier has that name, or no model gave a
                valid answer.
        """
        definition = self._required(name)

        async def graded(asked: str, timeout_s: float | None) -> float:
            return definition.score_of(
                await self.label(definition, text, asked, timeout_s)
            )

        return await self.first_answer(
            definition,
            lambda client: _typesafe_score(client, definition, text),
            graded,
            backup=model,
            typesafe=typesafe,
        )

    async def check(self, name: str, text: str, *, model: str | None = None) -> Checked:
        """Ask every check a definition declares; say which ones trip.

        ``jev`` scores them all in one request, each against its own threshold.
        Any other model names them in one turn.

        Args:
            name: Which classifier definition to run.
            text: The text to judge.
            model: Backup model for this call; else the configured one.

        Returns:
            The checks asked, each at the threshold it was held to, those that
            tripped, and the scores ``jev`` gave.

        Raises:
            ClassifierError: If no classifier has that name, it declares no
                usable checks, or no model answered them properly.
        """
        definition = self._required(name)
        if not definition.checks:
            raise ClassifierError(f"classifier '{name}' has no usable checks")
        # A name no check declares in the config is ignored.
        held = self.settings(name).thresholds
        checks = tuple(
            replace(check, threshold=held.get(check.name, check.threshold))
            for check in definition.checks
        )

        async def scored(client: Asker) -> Checked:
            scores = await score_checks(client, definition.prompt, checks, text, name)
            tripped = tuple(c for c in checks if scores[c.name] >= c.threshold)
            return Checked(checks, tripped, scores)

        async def named(asked: str, timeout_s: float | None) -> Checked:
            tripped = await self._ask_model(
                definition,
                fallback_prompt(definition.prompt, checks),
                text,
                asked,
                timeout_s,
                lambda reply: match_checks(reply, checks),
            )
            return Checked(checks, tripped)

        return await self.first_answer(definition, scored, named, backup=model)

    def order(
        self,
        definition: ClassifierDef,
        backup: str | None = None,
        *,
        models: ClassifierModels | None = None,
    ) -> tuple[str, ...]:
        """List the models a classifier is asked with, the first one first.

        Args:
            definition: The classifier's definition.
            backup: Backup model for this call; else the configured one, else the
                default model.
            models: The models to order by; None is the ones in use now. The
                settings page previews a save with the models it would write.

        Returns:
            One or two model names. With no first model configured that is
            ``jev`` if there is a TypeSafe key, else the backup alone.
        """
        models = models or self._models
        named = backup or models.backup(definition.name)
        backup = self._own_model(named) or self._default_model()
        keyed = self.typesafe is not None
        first = self._own_model(models.first(definition, keyed=keyed)) or backup
        return (first,) if first == backup else (first, backup)

    async def first_answer[T](
        self,
        definition: ClassifierDef,
        ask_typesafe: Callable[[Asker], Awaitable[T]],
        ask_model: Callable[[str, float | None], Awaitable[T]],
        *,
        backup: str | None = None,
        typesafe: bool = True,
    ) -> T:
        """Ask a classifier's models in order until one answers, and audit it.

        Args:
            definition: The classifier's definition.
            ask_typesafe: Asks ``jev`` through its client; raises on failure.
            ask_model: Asks any other model, by name and the seconds a turn may
                take; raises on failure.
            backup: Backup model for this call; else the configured one.
            typesafe: False skips ``jev``, as having no key does.

        Returns:
            The first answer given.

        Raises:
            ClassifierError: If no model answered.
        """
        order = self.order(definition, backup)
        client = self.typesafe if typesafe else None
        usable = [model for model in order if model != JEV or client is not None]
        answered: str | None = None
        failure: Exception | None = None
        try:
            for model in usable:
                try:
                    if model == JEV and client is not None:
                        answer = await ask_typesafe(client)
                    else:
                        # The last one has nobody to leave time for.
                        bound = None if model == usable[-1] else self._timeout_s
                        answer = await ask_model(model, bound)
                except Exception as exc:  # whatever went wrong, the next one is asked
                    logger.warning(
                        "classifier %s: %s failed: %r", definition.name, model, exc
                    )
                    failure = exc
                else:
                    answered = model
                    return answer
            raise ClassifierError(
                f"classifier '{definition.name}' got no valid answer"
            ) from failure
        finally:
            self.record(
                definition.name, answered, backup=answered not in (None, order[0])
            )

    def record(self, name: str, model: str | None, *, backup: bool) -> None:
        """Audit one run. A write that fails is logged, never raised.

        Args:
            name: The classifier's name.
            model: The model that answered; None when none did.
            backup: Whether that model was the backup.
        """
        if self._audit is None:
            return
        try:
            self._audit.record(
                "classifier", classifier=name, model=model, backup=backup
            )
        except OSError:
            logger.exception("classifier %s: audit write failed", name)

    async def label(
        self, definition: ClassifierDef, text: str, model: str, timeout_s: float | None
    ) -> str:
        """Have one model, not ``jev``, pick a label.

        Args:
            definition: The classifier's definition.
            text: The text to classify.
            model: The model to ask.
            timeout_s: Seconds it may take; None for no bound.

        Returns:
            One of the definition's declared labels.

        Raises:
            ClassifierError: If three replies held no valid label.
            TimeoutError: If it took too long.
        """
        system = (
            f"{definition.prompt}\n\nRespond with exactly one of these labels "
            "and nothing else:\n" + "\n".join(definition.labels)
        )
        return await self._ask_model(
            definition,
            system,
            text,
            model,
            timeout_s,
            lambda reply: _match_label(reply, definition.labels),
        )

    async def _ask_model[T](
        self,
        definition: ClassifierDef,
        system: str,
        text: str,
        model: str,
        timeout_s: float | None,
        parse: Callable[[str], T | None],
    ) -> T:
        """Run a model turn until ``parse`` reads its reply, three at most."""
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ]
        async with asyncio.timeout(timeout_s):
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

    def _required(self, name: str) -> ClassifierDef:
        definition = self._registry.get(name)
        if definition is None:
            raise ClassifierError(f"no classifier named '{name}'")
        return definition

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
