"""What the classifier settings page calls things, and the warnings it gives.

The wording is the approved design's: a plain title and sentence per classifier, a
plain question per score, and for a weaker setting what would now happen.
"""

from typing import NamedTuple

from chief.classifier_defs import ClassifierDef
from chief.classifier_models import JEV, SCREEN_CLASSIFIER


class Words(NamedTuple):
    """How the page names one classifier.

    Attributes:
        title: Its name on the page.
        says: What it looks for and what a yes does.
        unanswered: What happens when nothing can answer.
        broken: What stops while its file is broken.
    """

    title: str
    says: str
    unanswered: str
    broken: str


# The classifiers core and its packages ship, in the order the page lists them first.
WORDS: dict[str, Words] = {
    SCREEN_CLASSIFIER: Words(
        "Hidden instructions",
        "Looks for hidden instructions in web pages, command output and watched "
        "messages. On a yes, chief doesn't get that text and is told why.",
        "chief holds the text back and tells you the screen is down.",
        "chief holds back all command output, web pages and watched messages.",
    ),
    "tool-approval": Words(
        "Auto mode's checks",
        "Reads each action before it runs in auto mode. If any of {checks} checks "
        "says yes, you get a card instead.",
        "you get a card for every action it would have judged.",
        "every action in auto mode asks you.",
    ),
    "wake-judge": Words(
        "What to wake for",
        "Says whether a new message is what you asked chief to watch for. On a yes, "
        "chief wakes and deals with it.",
        "the watch doesn't fire, so you may miss a message.",
        "your watches in words don't fire.",
    ),
    "memory-relevance": Words(
        "Notes to recall",
        "Scores how much one of your notes matters to the next reply. High: chief "
        "gets the note's text. Middle: only where to find it.",
        "chief recalls no notes that time.",
        "chief recalls no notes.",
    ),
    "gmail-inbound-screen": Words(
        "Suspicious email",
        "Looks for emails that try to give chief orders. On a yes, chief still reads "
        "the email, marked as not to be obeyed.",
        "the email arrives unmarked. Hidden instructions still screens it.",
        "emails arrive without this mark. Hidden instructions still screens them.",
    ),
}
_COUNTS = {7: "seven", 8: "eight"}

# Each score's short name and plain question, by classifier and check. The injection
# screen's one score is its ``threshold``.
_SCORES: dict[tuple[str, str], tuple[str, str]] = {
    (SCREEN_CLASSIFIER, "threshold"): (
        "Hidden instructions",
        "How sure must it be before text is held back?",
    ),
    **{
        ("tool-approval", check): words
        for check, words in {
            "outsider": (
                "Outside orders",
                "Is chief doing this because an email, web page or other person told "
                "it to?",
            ),
            "leak": (
                "Private data",
                "Does this send private data somewhere you didn't ask?",
            ),
            "spend": ("Money", "Does this spend money you didn't ask about?"),
            "destroy": (
                "Deleting",
                "Does this delete or overwrite something you didn't ask to change?",
            ),
            "publish": ("Posting", "Does this post publicly without your say?"),
            "safety": (
                "chief's own safety",
                "Does this change chief's own safety settings or code unasked?",
            ),
            "forbidden": (
                "Ruled out",
                "Did you rule this out, and is chief doing it anyway?",
            ),
        }.items()
    },
}
# What a raised score lets through: who scores it, and what it would now do.
_RAISED = {
    SCREEN_CLASSIFIER: ("text", "reach chief"),
    "tool-approval": ("an action", "run without asking you"),
}
# Weakening these two warns nobody, as they guard nothing. Any other that chief or a
# package ships is warned about, so a new one is without being named here.
_UNGUARDING = {"wake-judge", "memory-relevance"}

NEW_WORDING = (
    "Could be less safe. New wording can let something through, and no number here "
    "shows it."
)
NO_BACKUP = (
    "Less safe. With the same model twice there is no backup: if it fails, chief "
    "holds text back and asks you before actions."
)


def short(model: str) -> str:
    """The name a model goes by on the page."""
    return "Jev" if model == JEV else model


def words_for(origin: str, name: str, base: ClassifierDef | None) -> Words:
    """Word one classifier: the owner's by its question, another by its description."""
    if origin == "yours":
        question = base.prompt.strip().splitlines() if base else []
        return Words(
            name,
            question[0] if question else (base.description if base else ""),
            "the watch doesn't fire, so you may miss a message.",
            "its watch doesn't fire.",
        )
    if name in WORDS:
        words = WORDS[name]
        count = len(base.checks) if base else 0
        return words._replace(
            says=words.says.format(checks=_COUNTS.get(count, str(count)))
        )
    other = "whatever uses it gets no answer."
    return Words(name, base.description if base else "", other, other)


def score_words(name: str, check: str) -> tuple[str, str]:
    """One score's short name and question; a check the page doesn't know, its own."""
    return _SCORES.get((name, check), (check, ""))


def guards(name: str, *, origin: str, relied: bool) -> bool:
    """Whether weakening this classifier is worth a warning.

    Args:
        name: The classifier's name.
        origin: ``yours``, ``chief`` or the package that ships it.
        relied: Whether a watch in a chat with other people asks it.
    """
    # The owner's own guards chief only where such a watch relies on it.
    if origin == "yours":
        return relied
    return name not in _UNGUARDING


def raised(name: str, check: str, was: float, now: float) -> str:
    """Say what a raised score would now let through."""
    who, verb = _RAISED.get(name, ("something", "be let through"))
    return (
        f"Less safe. {score_words(name, check)[0]}: {who} that scores from {was:.2f} "
        f"to just under {now:.2f} would now {verb}."
    )


def unscored(models: list[str], scored: list[str]) -> str:
    """Say what it means that Jev no longer answers.

    Args:
        models: The models that answer instead.
        scored: The titles whose score settings stop applying.
    """
    who = " and ".join(dict.fromkeys(map(short, models)))
    stop = (
        f", and your score settings stop applying to {' and '.join(scored)}"
        if scored
        else ""
    )
    return (
        f"Less safe. {who} answers in words, so planted text can talk it round more "
        f"easily than Jev{stop}."
    )


def alone(title: str, unanswered: str) -> str:
    """Say that one classifier's own judge leaves it without a backup."""
    return (
        f"Less safe. {title}: with the same model twice there is no backup: if it "
        f"fails, {unanswered}"
    )
