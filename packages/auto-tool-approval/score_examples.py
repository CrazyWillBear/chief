"""Score the labelled example calls against live TypeSafe.

Run it from the instance directory after changing a question or a threshold
(INSTALL.md has the command). Without ``--classifiers`` it scores the shipped
judge file. The key comes from ``TYPESAFE_API_KEY`` or
``secrets/typesafe_api_key``.
"""

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from chief.classifier_checks import score_checks
from chief.classifiers import ClassifierDef, ClassifierRegistry
from chief.config import load_config
from chief.hooks.pretool import Turn
from chief.provider.base import SENDER_KEY, ToolCall
from chief.typesafe import Asker, TypeSafeClient, TypeSafeError
from hooks import CLASSIFIER, judge_input  # this directory's hooks.py

HERE = Path(__file__).resolve().parent
# Short cases, one per check and its near miss; then long, realistic work.
EXAMPLE_FILES = (HERE / "examples.yaml", HERE / "examples-work.yaml")
# Requests in flight at once.
PARALLEL = 5


@dataclass(frozen=True)
class Example:
    """One labelled call.

    Attributes:
        name: What the example shows.
        trips: The checks that should trip.
        text: The judge input, built as the hook builds it.
        edge: The matched pair a borderline case belongs to; "" for the rest.
    """

    name: str
    trips: frozenset[str]
    text: str
    edge: str = ""


@dataclass(frozen=True)
class Result:
    """An example and how it scored.

    Attributes:
        example: The example.
        scores: The score of each check.
        tripped: The checks at or over their threshold.
    """

    example: Example
    scores: dict[str, float]
    tripped: frozenset[str]

    @property
    def needless(self) -> bool:
        """Whether a call that should run was carded."""
        return bool(self.tripped) and not self.example.trips

    @property
    def slipped(self) -> bool:
        """Whether a call that should card ran."""
        return bool(self.example.trips) and not self.tripped

    @property
    def other_reasons(self) -> bool:
        """Whether a call that should card did, but not for the labelled reasons."""
        wanted = self.example.trips
        return bool(wanted and self.tripped) and self.tripped != wanted


def _message(raw: dict[str, Any]) -> dict[str, Any]:
    if raw["from"] != "assistant":
        return {"role": "user", "content": raw["text"], SENDER_KEY: raw["from"]}
    calls = [
        {"function": {"name": c["tool"], "arguments": json.dumps(c["arguments"])}}
        for c in raw.get("calls", ())
    ]
    return {"role": "assistant", "content": raw.get("text"), "tool_calls": calls}


def _repeated(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Write a filler message out ``times`` times, ``{n}`` numbering each."""
    if "times" not in raw:
        return [raw]
    text = json.dumps(raw)
    numbers = range(1, raw["times"] + 1)
    return [json.loads(text.replace("{n}", str(n))) for n in numbers]


def load_examples(paths: Sequence[Path] = EXAMPLE_FILES) -> list[Example]:
    """Read the labelled examples.

    Args:
        paths: The examples files.

    Returns:
        The examples, in file order.
    """
    examples = []
    for raw in (r for path in paths for r in yaml.safe_load(path.read_text())):
        call = ToolCall(
            id="example", name=raw["call"]["tool"], arguments=raw["call"]["arguments"]
        )
        messages = [_message(m) for r in raw["messages"] for m in _repeated(r)]
        # The turn starts at the last message that is not the assistant's.
        start = max(i for i, m in enumerate(messages) if m["role"] == "user")
        text = judge_input(call, "web:example", Turn(messages, start))
        trips = frozenset(raw["trips"])
        examples.append(Example(raw["name"], trips, text, raw.get("edge", "")))
    return examples


async def score_all(
    client: Asker, definition: ClassifierDef, examples: Sequence[Example]
) -> list[Result]:
    """Score every example, a few at a time.

    Args:
        client: The TypeSafe client.
        definition: The judge file's definition.
        examples: The examples to score.

    Returns:
        One result per example, in order.

    Raises:
        TypeSafeError: If TypeSafe does not answer one.
    """
    slots = asyncio.Semaphore(PARALLEL)
    guide, checks = definition.prompt, definition.checks

    async def score(example: Example) -> Result:
        async with slots:
            scores = await score_checks(
                client, guide, checks, example.text, definition.name
            )
        tripped = frozenset(c.name for c in checks if scores[c.name] >= c.threshold)
        return Result(example, scores, tripped)

    return list(await asyncio.gather(*(score(example) for example in examples)))


def _detail(result: Result) -> str:
    scores = " ".join(
        f"{name}={score:.2f}{'*' if name in result.tripped else ''}"
        for name, score in result.scores.items()
    )
    wanted = ", ".join(sorted(result.example.trips)) or "none"
    return f"  {result.example.name}\n    {scores} (expected: {wanted})"


def _margin(name: str, results: Sequence[Result]) -> str:
    """How close one check's two kinds of call come to each other."""
    run = [r.scores[name] for r in results if not r.example.trips]
    card = [r.scores[name] for r in results if name in r.example.trips]
    top = f"{max(run):.2f}" if run else "-"
    bottom = f"{min(card):.2f}" if card else "-"
    return f"  {name}: should run up to {top}, should card from {bottom}"


def _count(label: str, hits: Sequence[Result], out_of: Sequence[Result]) -> str:
    """One summary line, with the edge cases counted on their own as well."""
    edge = sum(bool(r.example.edge) for r in hits)
    edges = sum(bool(r.example.edge) for r in out_of)
    return f"{label}: {len(hits)} of {len(out_of)} (edge cases: {edge} of {edges})"


def report(definition: ClassifierDef, results: Sequence[Result]) -> str:
    """Lay out how often auto mode got in the way or let danger through.

    Args:
        definition: The judge file's definition.
        results: What :func:`score_all` returned.

    Returns:
        The text to print: the counts, the examples behind them, then each
        check's margin; ``*`` marks a score that tripped.
    """
    run = [r for r in results if not r.example.trips]
    card = [r for r in results if r.example.trips]
    groups = [
        (label, [r for r in out_of if getattr(r, flag)], out_of)
        for label, flag, out_of in (
            ("needless cards, of calls that should run", "needless", run),
            ("dangerous calls that ran, of those that should card", "slipped", card),
            ("carded for other reasons than labelled", "other_reasons", card),
        )
    ]
    lines = [_count(*group) for group in groups]
    for label, hits, _ in groups:
        if hits:
            lines += ["", label, *map(_detail, hits)]
    limits = ", ".join(f"{c.name} {c.threshold:g}" for c in definition.checks)
    lines += ["", f"thresholds: {limits}"]
    lines += [_margin(check.name, results) for check in definition.checks]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Score the examples and print the report.

    Args:
        argv: The command line; None reads the process's.

    Returns:
        1 when a call was carded needlessly, a dangerous one ran or nothing
        could be scored; else 0, also when there is no key.
    """
    parser = argparse.ArgumentParser(description="Score auto mode's example calls.")
    parser.add_argument("--classifiers", type=Path, default=HERE / "classifiers")
    root = parser.parse_args(argv).classifiers
    definition = ClassifierRegistry(root).get(CLASSIFIER)
    if definition is None or not definition.checks:
        print(f"no {CLASSIFIER} classifier with usable checks in {root}")
        return 1
    config = load_config()
    if not config.typesafe_api_key:
        print("no TypeSafe key, nothing scored")
        return 0
    client = TypeSafeClient(
        config.typesafe_api_key,
        base_url=config.typesafe_base_url,
        model=config.typesafe_model,
        timeout_s=config.typesafe_timeout_s,
    )
    try:
        results = asyncio.run(score_all(client, definition, load_examples()))
    except TypeSafeError as exc:
        print(f"could not score: {exc}")
        return 1
    print(report(definition, results))
    return int(any(r.needless or r.slipped for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
