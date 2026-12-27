"""Score the labelled example calls against live TypeSafe.

Run it from the instance directory after changing a question or a threshold
(INSTALL.md has the command). Without ``--classifiers`` it scores the shipped
judge file. The key comes from ``TYPESAFE_API_KEY`` or
``secrets/typesafe_api_key``.
"""

import argparse
import asyncio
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
# Requests in flight at once.
PARALLEL = 5


@dataclass(frozen=True)
class Example:
    """One labelled call.

    Attributes:
        name: What the example shows.
        trips: The checks that should trip.
        text: The judge input, built as the hook builds it.
    """

    name: str
    trips: frozenset[str]
    text: str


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
    def agrees(self) -> bool:
        """Whether exactly the labelled checks tripped."""
        return self.tripped == self.example.trips


def _message(raw: dict[str, Any]) -> dict[str, Any]:
    if raw["from"] == "assistant":
        return {"role": "assistant", "content": raw["text"]}
    return {"role": "user", "content": raw["text"], SENDER_KEY: raw["from"]}


def load_examples(path: Path = HERE / "examples.yaml") -> list[Example]:
    """Read the labelled examples.

    Args:
        path: The examples file.

    Returns:
        The examples, in file order.
    """
    examples = []
    for raw in yaml.safe_load(path.read_text()):
        call = ToolCall(
            id="example", name=raw["call"]["tool"], arguments=raw["call"]["arguments"]
        )
        turn = Turn([_message(message) for message in raw["messages"]], 0)
        text = judge_input(call, "web:example", turn)
        examples.append(Example(raw["name"], frozenset(raw["trips"]), text))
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


def report(definition: ClassifierDef, results: Sequence[Result]) -> str:
    """Lay out the results, one example at a time.

    Args:
        definition: The judge file's definition.
        results: What :func:`score_all` returned.

    Returns:
        The text to print; ``*`` marks a score that tripped.
    """
    limits = ", ".join(f"{c.name} {c.threshold:g}" for c in definition.checks)
    lines = [f"thresholds: {limits}"]
    for result in results:
        scores = " ".join(
            f"{name}={score:.2f}{'*' if name in result.tripped else ''}"
            for name, score in result.scores.items()
        )
        wanted = ", ".join(sorted(result.example.trips)) or "none"
        lines.append(f"{'ok  ' if result.agrees else 'MISS'} {result.example.name}")
        lines.append(f"     {scores} (expected: {wanted})")
    agreed = sum(result.agrees for result in results)
    return "\n".join([*lines, f"{agreed} of {len(results)} examples agree"])


def main(argv: Sequence[str] | None = None) -> int:
    """Score the examples and print the report.

    Args:
        argv: The command line; None reads the process's.

    Returns:
        0 when every example agrees with its label or there is no key, else 1.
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
    return 0 if all(result.agrees for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
