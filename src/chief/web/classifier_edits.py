"""The checks a classifier save runs before writing, and the text they build.

Each takes a file's text and the values a draft gives, and returns the new text, the
sentences a save is shown, or raises ``Refusal``. None of them touches the disk.
"""

from pathlib import Path
from typing import Any

from chief import classifier_files as cf
from chief.classifier_defs import ClassifierDef, parse_definition
from chief.classifier_models import SCREEN_CLASSIFIER
from chief.config import ClassifierSettings, Config
from chief.config.write import pinned
from chief.persistence.models import MonitorRow
from chief.web.classifier_view import Loaded
from chief.web.json_routes import Refusal

LOW, HIGH = 0.05, 0.95


def valid(folder: Path, file: str, text: str) -> ClassifierDef:
    """Parse the text a save would write; refuse if it would not be a classifier."""
    definition = parse_definition(folder / file, text)
    if definition is None:
        raise Refusal(f"{file} wouldn't be a valid classifier after this change.")
    return definition


def breaks(
    watch: MonitorRow, usable: ClassifierDef, labels: list[str], yes: str
) -> bool:
    """Whether an edit would change what a watch fires on.

    A watch fires on its fire label, or on the yes answer when it has none. Moving
    the yes answer breaks a watch on it; so does removing the watch's label.
    """
    old = usable.counts_as_yes
    fire = watch.predicate.get("fire_label") or old
    return fire not in labels or (fire == old and yes != old)


def in_range(value: float) -> None:
    """Refuse a score outside the range a check or the screen may use."""
    if not LOW <= value <= HIGH:
        raise Refusal(f"A score runs from {LOW} to {HIGH}; {value} is outside that.")


def effective(
    name: str, loaded: Loaded, settings: ClassifierSettings, cfg: Config
) -> dict[str, float]:
    """The score each check, and the injection screen, flags at under these settings."""
    values: dict[str, float] = {}
    if loaded.usable is not None:
        values = {
            c.name: settings.thresholds.get(c.name, c.threshold)
            for c in loaded.usable.checks
        }
    if name == SCREEN_CLASSIFIER:
        default = cfg.typesafe_screen_threshold
        values["threshold"] = (
            default if settings.threshold is None else settings.threshold
        )
    return values


def wording_of(
    question: str, answers: list[str], yes: str
) -> tuple[str, list[str], str]:
    """Check a question and its answers; return the body, the labels and the yes one."""
    labels = [answer.strip() for answer in answers]
    yes = yes.strip()
    if not question.strip():
        raise Refusal("The question can't be empty.")
    one_line = all(len(label.splitlines()) == 1 for label in labels)
    if not 2 <= len(labels) <= 8 or not one_line:
        raise Refusal("Give 2 to 8 answers, one line each.")
    if len({label.lower() for label in labels}) != len(labels):
        raise Refusal("The answers must be different from each other.")
    if yes not in labels:
        raise Refusal("The yes answer must be one of the answers.")
    return question.strip() + "\n", labels, yes


def set_meta(document: Any, labels: list[str], yes: str) -> None:
    """Set a classifier's answers and yes answer in its frontmatter, in place."""
    document["labels"] = pinned(labels)
    document["counts_as_yes"] = pinned(yes)
    scores = document.get("scores")
    if scores is not None:
        for key in [key for key in scores if key not in labels]:
            del scores[key]


def set_questions(document: Any, questions: dict[str, str]) -> None:
    """Set the question of each named check in the frontmatter, in place."""
    for check in document["checks"]:
        if check["name"] in questions:
            check["question"] = pinned(questions[check["name"]])


def reword(
    file: str, text: str, body: str | None, questions: dict[str, str], checks: set[str]
) -> str:
    """Apply a draft's question and body changes to a file's text."""
    for check, question in questions.items():
        if check not in checks:
            raise Refusal(f"{check} isn't a check of {file}.")
        if not question.strip():
            raise Refusal("A question can't be empty.")
    if body is not None and not body.strip():
        raise Refusal("A classifier's body can't be empty.")
    try:
        if questions:
            text = cf.rewrite(text, lambda doc: set_questions(doc, questions))
        if body is not None:
            text = cf.with_body(text, body)
    except ValueError as exc:
        raise Refusal(f"{file} wasn't changed: {exc}") from exc
    return text


def sentences(
    title: str, now: ClassifierSettings, new: ClassifierSettings
) -> list[str]:
    """One sentence per model, threshold and check score that changes."""
    out = []
    if new.model != now.model:
        out.append(
            f"{title} model: {now.model or 'default'} → {new.model or 'default'}."
        )
    if new.threshold != now.threshold:
        old, value = now.threshold or "default", new.threshold or "default"
        out.append(f"{title} threshold: {old} → {value}.")
    for check in sorted(set(now.thresholds) | set(new.thresholds)):
        old = now.thresholds.get(check, "the file's")
        value = new.thresholds.get(check, "the file's")
        if old != value:
            out.append(f"{title} check {check} score: {old} → {value}.")
    return out
