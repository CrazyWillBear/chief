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
from chief.web.classifier_words import score_words, short
from chief.web.json_routes import Refusal

LOW, HIGH = 0.05, 0.95
OWN_ONLY = "{} is core's or a package's; only yours can be edited or deleted."
_ROLES = {"classifier": "Judge", "classifier_backup": "Backup"}


def valid(folder: Path, file: str, text: str) -> ClassifierDef:
    """Parse the text a save would write; refuse if it would not be a classifier."""
    definition = parse_definition(folder / file, text)
    if definition is None:
        raise Refusal(f"{file} wouldn't be a valid classifier after this change.")
    return definition


def own_edit(
    file: str,
    name: str,
    loaded: Loaded,
    body: str | None,
    answers: list[str] | None,
    yes: str | None,
    watches: list[MonitorRow],
) -> tuple[str | None, str | None, list[str]]:
    """A new question, answers or yes answer for a classifier of the owner's.

    Returns:
        The file's text with its answers set, the body still to write into it, and
        what a save is shown. A file with checks keeps its wording path.

    Raises:
        Refusal: When answers can't be changed here, or a watch would fire on
            something else.
    """
    text, usable = loaded.text, loaded.usable
    reanswered = answers is not None or yes is not None
    if reanswered and loaded.entry.origin != "yours":
        raise Refusal(OWN_ONLY.format(file))
    if text is None or usable is None or usable.checks or not usable.labels:
        if reanswered:
            raise Refusal(
                f"{file} has checks, or it doesn't read, so it can't be edited here."
            )
        return text, body, []
    used = " and ".join(f"“{watch.description}”" for watch in watches)
    said = []
    if body is not None:
        body = body.strip() + "\n"
        if body.strip() != usable.prompt.strip():
            wakes = f" It changes what {used} wakes you for." if used else ""
            said.append(f"{name}: new question.{wakes}")
    if reanswered:
        was = usable.counts_as_yes or ""
        _, labels, yes = wording_of(
            usable.prompt if body is None else body,
            list(usable.labels) if answers is None else answers,
            was if yes is None else yes,
        )
        broken = [watch for watch in watches if breaks(watch, usable, yes)]
        if broken:
            ids = ", ".join(f"#{watch.id}" for watch in broken)
            raise Refusal(
                f"Watch {ids} would fire on something else after this edit; "
                "delete the watch first, or keep its answer."
            )
        if (labels, yes) != (list(usable.labels), was):
            try:
                text = cf.rewrite(text, lambda doc: set_meta(doc, labels, yes))
            except ValueError as exc:
                raise Refusal(f"{file} wasn't changed: {exc}") from exc
            said.append(
                f"{name}: answers are now {', '.join(labels)}; “{yes}” is the yes."
            )
        if used and was and yes != was:
            said.append(f"{used} will wake on “{yes}” instead of “{was}”.")
    return text, body, said


def breaks(watch: MonitorRow, usable: ClassifierDef, yes: str) -> bool:
    """Whether naming ``yes`` as the yes answer would change what a watch fires on.

    A watch follows the file's yes answer, also when it is renamed. Only one on a file
    that names none yet waits for its own fire label, which naming another would drop.
    """
    return usable.counts_as_yes is None and watch.predicate.get("fire_label") != yes


def in_range(value: float) -> None:
    """Refuse a score outside the range a check or the screen may use."""
    if not LOW <= value <= HIGH:
        raise Refusal(f"A score runs from {LOW} to {HIGH}; {value} is outside that.")


def effective(
    name: str,
    answering: ClassifierDef | None,
    settings: ClassifierSettings,
    cfg: Config,
) -> dict[str, float]:
    """The score each check, and the injection screen, flags at under these settings.

    ``answering`` is the definition that answers for the name, which is not the one
    of a second file that has it too.
    """
    values: dict[str, float] = {}
    if answering is not None:
        values = {
            c.name: settings.thresholds.get(c.name, c.threshold)
            for c in answering.checks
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


def role_change(
    role: str, current: str | None, new: str | None, asked: str, then: str
) -> str:
    """One sentence for a changed judge or backup.

    Args:
        role: The ``models`` role.
        current: The model it names now; None while unset.
        new: The model the save names; None to unset it.
        asked: Who answers the role while it is unset, as things are.
        then: Who would answer it unset after the save.
    """
    was, now = current or asked, new or then
    if was == now:  # only the setting moves, which the design has no sentence for
        return f"{_ROLES[role]} model: {current or 'unset'} → {new or 'unset'}."
    return f"{_ROLES[role]}: {short(was)} to {short(now)}."


def wording_changes(
    title: str, loaded: Loaded, new: ClassifierDef, said: list[str]
) -> list[str]:
    """What a save is told of changed wording.

    Args:
        title: The classifier's name on the page.
        loaded: The file as it reads now.
        new: The definition the save would write.
        said: What an edit of one of the owner's already says.
    """
    origin = loaded.entry.origin
    if origin == "yours":
        return said or [f"{title}: wording changed."]
    owner = "chief" if origin == "chief" else "the package"
    shipped = None if loaded.shipped is None else _wording(loaded.shipped)
    if _wording(new) == shipped:
        return [f"{title}: {owner}'s wording."]
    kept = ""
    if loaded.usable is not None and _wording(loaded.usable) == shipped:
        kept = f" It will keep your version when {owner} updates."
    return [f"{title}: new wording.{kept}"]


def _wording(definition: ClassifierDef) -> tuple[str, dict[str, str]]:
    """A classifier's body and each check's question."""
    questions = {c.name: c.question.strip() for c in definition.checks}
    return definition.prompt.strip(), questions


def sentences(
    name: str,
    title: str,
    now: ClassifierSettings,
    new: ClassifierSettings,
    before: dict[str, float],
    after: dict[str, float],
) -> list[str]:
    """One sentence per change of model or score.

    ``before`` and ``after`` are the scores in force, from :func:`effective`.
    """
    out = []
    if new.model != now.model:
        picked = f"uses {short(new.model)}" if new.model else "same as the others"
        out.append(f"{title}: {picked}.")
    out.extend(
        f"{score_words(name, check)[0]}: {score:.2f} to {after[check]:.2f}."
        for check, score in before.items()
        if after[check] != score
    )
    return out
