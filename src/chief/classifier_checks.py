"""Scored checks: the yes/no questions a classifier definition may declare.

Each check is asked on its own and trips at its own threshold. Its reason is
fixed text from the definition file, so nothing under judgment can word it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from chief.typesafe import Asker, TypeSafeError, noul

_NONE = "none"
_NAME = re.compile(r"[a-z][a-z0-9_-]*")


@dataclass(frozen=True)
class Check:
    """One declared check.

    Attributes:
        name: What the check is called in answers and to people.
        question: A yes/no question; yes (a score of 1) is the risk.
        threshold: The 0-1 score at which it trips.
        reason: The short reason shown when it does.
    """

    name: str
    question: str
    threshold: float
    reason: str


@dataclass(frozen=True)
class Checked:
    """What asking a definition's checks came to.

    Attributes:
        checks: Every check asked, with the threshold it was held to.
        tripped: Those that tripped, in declared order.
        scores: Each check's 0-1 score by name; None when a model answered,
            which names the checks without scoring them.
    """

    checks: tuple[Check, ...]
    tripped: tuple[Check, ...]
    scores: Mapping[str, float] | None = None


_FIELDS = {field.name for field in fields(Check)}


def check_problems(raw: object) -> list[str]:
    """Check the shape of a definition's ``checks`` value.

    Args:
        raw: The value as parsed from the frontmatter.

    Returns:
        One message per problem; empty means :func:`parse_checks` accepts it.
    """
    if not isinstance(raw, list) or not raw:
        return ["'checks' must be a non-empty list"]
    problems: list[str] = []
    seen: set[str] = set()
    for number, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict) or set(entry) != _FIELDS:
            wanted = ", ".join(sorted(_FIELDS))
            problems.append(f"checks entry {number} must have exactly: {wanted}")
            continue
        problems.extend(f"checks entry {number}: {p}" for p in _entry_problems(entry))
        name = str(entry["name"])
        if name in seen:
            problems.append(f"checks entry {number}: name {name!r} is used twice")
        seen.add(name)
    return problems


def _entry_problems(entry: dict[str, Any]) -> list[str]:
    problems = []
    name, threshold = entry["name"], entry["threshold"]
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name == _NONE:
        problems.append(f"bad name {name!r}")
    for key in ("question", "reason"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            problems.append(f"{key!r} must be text")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int | float)
        or not 0 <= threshold <= 1
    ):
        problems.append("'threshold' must be a number from 0 to 1")
    return problems


def parse_checks(raw: object) -> tuple[Check, ...]:
    """Read a definition's ``checks`` value, all of it or none.

    Args:
        raw: The value as parsed from the frontmatter.

    Returns:
        The checks, in file order.

    Raises:
        ValueError: If any entry is malformed.
    """
    if problems := check_problems(raw):
        raise ValueError("; ".join(problems))
    assert isinstance(raw, list)
    return tuple(
        Check(
            name=entry["name"],
            question=entry["question"].strip(),
            threshold=float(entry["threshold"]),
            reason=entry["reason"].strip(),
        )
        for entry in raw
    )


async def score_checks(
    client: Asker, guide: str, checks: tuple[Check, ...], text: str, classifier: str
) -> dict[str, float]:
    """Score every check in one TypeSafe request.

    Args:
        client: The TypeSafe client.
        guide: The definition's body, which every question is read with.
        checks: The declared checks.
        text: The text to judge.
        classifier: The definition's name, which the cost is booked under.

    Returns:
        A 0-1 score per check, by name.

    Raises:
        TypeSafeError: If the request fails or an answer is not a score.
    """
    answers = await client.ask(
        {"text": text},
        {check.name: noul(f"{guide}\n\n{check.question}") for check in checks},
        spend_key=f"classifier:{classifier}",
    )
    scores: dict[str, float] = {}
    for check in checks:
        answer = answers.get(check.name)
        if answer is None or answer.type != "noul" or answer.noul is None:
            raise TypeSafeError(f"check {check.name!r} was not answered with a noul")
        scores[check.name] = answer.noul
    return scores


def fallback_prompt(guide: str, checks: tuple[Check, ...]) -> str:
    """Build the system prompt that asks a model which checks trip.

    Args:
        guide: The definition's body.
        checks: The declared checks.

    Returns:
        The prompt; :func:`match_checks` reads its reply.
    """
    questions = "\n".join(f"- {check.name}: {check.question}" for check in checks)
    return (
        f"{guide}\n\nAnswer each of these questions yes or no:\n{questions}\n\n"
        "Respond with only the names of the questions whose answer is clearly "
        "yes, separated by commas, or with NONE when there are none. Write "
        "nothing else."
    )


def match_checks(reply: str, checks: tuple[Check, ...]) -> tuple[Check, ...] | None:
    """Read which checks a model named.

    Args:
        reply: The model's reply.
        checks: The declared checks.

    Returns:
        The named checks, in declared order, none of them for a lone ``NONE``;
        None when the reply is anything but such a list.
    """
    words = [word.strip(".`*'\"") for word in re.split(r"[\s,]+", reply.lower())]
    named = {word for word in words if word}
    if named == {_NONE}:
        return ()
    if not named or not named <= {check.name for check in checks}:
        return None
    return tuple(check for check in checks if check.name in named)
