"""Report what auto mode decided over the last week.

The owner runs this in a terminal, as chief's user (INSTALL.md has the command).
With no argument it prints counts and a line per call worth a look; with a
record's id, that whole record, conversation text included. The owner's answers
come from the audit log.
"""

import argparse
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from chief.audit import AUDIT_NAME
from chief.config import load_config
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.home import enter_home
from chief.tools.shell.sandbox import SANDBOXED_ENV

# How the gate's audit outcome ends for a card this package asked for.
CARD = "hook:auto-tool-approval:ask+card:"
ANSWERS = {
    "once": "approved",
    "always": "approved",
    "here": "approved",
    "everywhere": "approved",
    "deny": "refused",
}
NO_ANSWER = "no answer"
# A call that ran counts as close when a score is this near its threshold.
NEAR = 0.1
SHOWN_CHARS = 100

Records = Mapping[str, dict[str, Any]]


def _carded(record: dict[str, Any]) -> bool:
    return bool(record["tripped"]) or record["answered_by"] is None


def _same_call(entry: dict[str, Any]) -> tuple[Any, ...]:
    """What a record and the audit entry for its card have in common."""
    arguments = json.dumps(entry.get("arguments"), sort_keys=True)
    return entry.get("thread"), entry.get("subagent"), entry.get("tool"), arguments


def card_answers(records: Records, audit: Path) -> dict[str, str]:
    """Find what the owner answered each card.

    The audit log has no card number, so an answer goes to the latest unanswered
    record of the same call: an earlier one's card was lost, as on a restart.

    Args:
        records: The records by id.
        audit: The audit log.

    Returns:
        "approved" or "refused" by record id; nothing for an unanswered card.

    Raises:
        OSError: The audit log could not be read.
    """
    waiting: dict[tuple[Any, ...], list[tuple[str, str]]] = {}
    for name, record in sorted(records.items(), key=lambda item: item[1]["ts"]):
        if _carded(record):
            waiting.setdefault(_same_call(record), []).append((record["ts"], name))
    answers: dict[str, str] = {}
    with audit.open() as log:
        for line in log:
            if CARD not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line cut short by a full disk
            state = str(entry.get("outcome")).rpartition(CARD)[2]
            if state in ("pending", "held"):
                continue
            open_cards = waiting.get(_same_call(entry), [])
            for index in reversed(range(len(open_cards))):
                if open_cards[index][0] <= entry["ts"]:
                    # Expired and withdrawn cards are taken too, unanswered.
                    name = open_cards.pop(index)[1]
                    if state in ANSWERS:
                        answers[name] = ANSWERS[state]
                    break
    return answers


def _printable(text: str, keep: str = "") -> str:
    """Escape control characters, so nothing recorded can drive the terminal."""
    return "".join(
        c if c.isprintable() or c in keep else c.encode("unicode_escape").decode()
        for c in text
    )


def _score(name: str, check: dict[str, Any]) -> str:
    score = check["score"]
    shown = "not scored" if score is None else f"{score:.2f}"
    return f"{name} {shown} (trips at {check['threshold']:g})"


def _near(record: dict[str, Any]) -> list[str]:
    """The checks a call that ran came close to tripping."""
    if _carded(record):
        return []
    return [
        name
        for name, check in record["checks"].items()
        if check["score"] is not None
        and round(check["threshold"] - check["score"], 6) <= NEAR
    ]


def _line(name: str, record: dict[str, Any], checks: Sequence[str]) -> str:
    arguments = json.dumps(record["arguments"])
    if len(arguments) > SHOWN_CHARS:
        arguments = arguments[:SHOWN_CHARS] + "..."
    why = ", ".join(_score(c, record["checks"][c]) for c in checks)
    return _printable(
        f"  {name}  {record['thread']}  {record['tool']} {arguments}"
        f"  {why or 'the risk check failed'}"
    )


def report(records: Records, answers: Mapping[str, str]) -> str:
    """Lay out the counts and the calls behind them.

    Args:
        records: The records by id.
        answers: What :func:`card_answers` found.

    Returns:
        The text to print: counts, then one short line per call.
    """
    cards = {name: r for name, r in records.items() if _carded(r)}
    by_answer = {
        label: [n for n in cards if answers.get(n, NO_ANSWER) == answer]
        for label, answer in (
            ("approved (likely needless)", "approved"),
            ("refused", "refused"),
            (NO_ANSWER, NO_ANSWER),
        )
    }
    failed = [n for n, r in records.items() if r["answered_by"] is None]
    near = [n for n, r in records.items() if _near(r)]
    lines = [
        "auto mode, the last 7 days",
        f"calls judged: {len(records)}",
        f"cards raised: {len(cards)}",
        *(f"  {label}: {len(names)}" for label, names in by_answer.items()),
        f"failures: {len(failed)}",
        f"ran close to a threshold: {len(near)}",
    ]
    for label, names in (*by_answer.items(), ("failures", failed)):
        if names:
            lines += ["", label]
            lines += [_line(n, records[n], records[n]["tripped"]) for n in names]
    if near:
        lines += ["", "ran close to a threshold"]
        lines += [_line(n, records[n], _near(records[n])) for n in near]
    if records:
        lines += ["", "To see one call whole, add its id to the command."]
    return "\n".join(lines)


def full(record: dict[str, Any], answer: str | None) -> str:
    """Lay out one record whole.

    Args:
        record: The record.
        answer: What the owner answered its card, if it had one and they did.

    Returns:
        Every field, then the judge's input as it read it.
    """
    fields = {key: value for key, value in record.items() if key != "input"}
    if _carded(record):
        fields["owner"] = answer or NO_ANSWER
    text = _printable(record["input"], keep="\n")
    return f"{json.dumps(fields, indent=2)}\n\njudge input:\n{text}"


def main(argv: Sequence[str] | None = None) -> int:
    """Print the report, or one record.

    Args:
        argv: The command line; None reads the process's.

    Returns:
        1 when the records could not be read or there is none with that id.
    """
    parser = argparse.ArgumentParser(description="Report auto mode's decisions.")
    parser.add_argument("id", nargs="?", help="show this record whole")
    wanted = parser.parse_args(argv).id
    if os.environ.get(SANDBOXED_ENV):
        # The folder looks empty from in here, which is not "nothing judged".
        print("chief's shell cannot see the records; run this in your own terminal")
        return 1
    enter_home()
    try:
        records, unreadable = DecisionRecords(Path(DECISIONS_DIR)).read()
    except OSError as exc:
        print(f"cannot read the records: {exc}")
        return 1
    try:
        audit = load_config().db_path.parent / AUDIT_NAME
        answers = card_answers(records, audit)
    except OSError as exc:
        print(f"cannot read the owner's answers: {exc}")
        answers = {}
    if wanted is None:
        print(report(records, answers))
        if unreadable:
            print(_printable(f"\ncould not be read: {', '.join(unreadable)}"))
        return 0
    if wanted not in records:
        print(_printable(f"no record {wanted}"))
        return 1
    print(full(records[wanted], answers.get(wanted)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
