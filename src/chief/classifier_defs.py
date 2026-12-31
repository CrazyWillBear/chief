"""Classifier definitions: the markdown files, their parser and validator.

A definition is a markdown file in the classifiers dir (YAML frontmatter: name,
description, labels, optional model, ``scores`` and ``counts_as_yes``; body: the
prompt). One may declare ``checks`` (``classifier_checks``) instead of labels, and
its body is then the guide every check's question shares.
"""

import logging
import re
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from chief import frontmatter
from chief.classifier_checks import Check, check_problems, parse_checks

logger = logging.getLogger(__name__)

#: Why a classifier file does not answer; the page and the boot notice both say it.
NOT_USED = "not used: another file has this name"
SHIPPED_MISSING = "not used: the shipped file with this name is missing"


class LabelSafeLoader(yaml.SafeLoader):  # type: ignore[misc]
    """Load YAML with unquoted ``YES``/``NO`` kept as label strings."""


# Cut the bool resolver down to true/false so ``labels: [YES, NO]`` stays strings.
LabelSafeLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in LabelSafeLoader.yaml_implicit_resolvers.items()
}
LabelSafeLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


@dataclass(frozen=True)
class ClassifierDef:
    """One parsed classifier definition file."""

    name: str
    description: str
    labels: tuple[str, ...]
    prompt: str
    model: str | None
    scores: dict[str, float] = field(default_factory=dict)
    checks: tuple[Check, ...] = ()
    # The label a monitor on this classifier fires on, so it needs no fire_label.
    counts_as_yes: str | None = None

    def score_of(self, label: str) -> float:
        """Map a label to its 0-1 score.

        Args:
            label: One of the declared labels.

        Returns:
            The declared score; else 1.0 for the first label, 0.0 for the rest.
        """
        if label in self.scores:
            return self.scores[label]
        return 1.0 if self.labels and label == self.labels[0] else 0.0


class ClassifierError(RuntimeError):
    """A classifier could not resolve a valid label (unknown name, no match)."""


class ClassifierRegistry:
    """Scans the classifiers dir for definitions."""

    def __init__(
        self, root: Path, shipped: Callable[[], Collection[str]] = lambda: ()
    ) -> None:
        """Point the registry at a classifiers directory.

        Args:
            root: Directory holding the ``*.md`` definitions.
            shipped: The file names core and the installed packages ship. It is asked
                only when a file claims a name besides its own or another's.
        """
        self._root = root
        self._shipped = shipped

    def scan(self) -> list[ClassifierDef]:
        """Parse every definition file in the directory.

        Returns:
            The definitions in use, sorted by file name. A file that cannot be read or
            parsed is skipped with a warning naming it; a file whose name another file
            holds is left out (see :meth:`unused`); ``README.md`` is not read.
        """
        return self._resolve()[0]

    def unused(self) -> dict[str, tuple[str, str]]:
        """The files that do not answer, because another file holds their name.

        Returns:
            ``{file name: (classifier name, file that holds it)}``.
        """
        return self._resolve()[1]

    def get(self, name: str) -> ClassifierDef | None:
        """Look up a definition by name.

        Args:
            name: The classifier's name.

        Returns:
            The definition, or None when no file declares that name.
        """
        return next((d for d in self.scan() if d.name == name), None)

    def _resolve(self) -> tuple[list[ClassifierDef], dict[str, tuple[str, str]]]:
        """Work out which file answers each name, and which files do not.

        A shipped file holds its own name, even while its copy is broken, renamed or
        missing.
        Of the other files that claim a name, the first by file name answers.
        """
        parsed = [(path, _parse(path)) for path in _definition_files(self._root)]
        claims = Counter(
            name for path, d in parsed for name in {path.stem, *([d.name] if d else [])}
        )
        # Asked only when a file claims a name besides its own or another's, as it
        # reads every package's manifest.
        # ponytail: each lookup reads them again while one does; cache if it costs.
        contested = any(n > 1 for n in claims.values()) or any(
            d is not None and d.name != path.stem for path, d in parsed
        )
        shipped = self._shipped() if contested else ()
        owners = {Path(file).stem: self._root / file for file in shipped}
        unused: dict[str, tuple[str, str]] = {}
        for path, d in sorted(parsed, key=lambda item: item[0].name not in shipped):
            if d is not None and owners.setdefault(d.name, path) != path:
                unused[path.name] = (d.name, owners[d.name].name)
        found = [d for path, d in parsed if d is not None and path.name not in unused]
        return found, unused


def _definition_files(root: Path) -> list[Path]:
    """List the definition files in a directory, sorted, ``README.md`` left out."""
    return [f for f in sorted(root.glob("*.md")) if f.name != "README.md"]


def _parse(path: Path) -> ClassifierDef | None:
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        # One bad file must not take the rest with it; whoever needs this one
        # finds no definition and fails closed.
        logger.warning("classifier %s: skipped: %s", path, exc)
        return None
    return parse_definition(path, text)


def parse_definition(path: Path, text: str) -> ClassifierDef | None:
    """Parse one definition's text.

    Args:
        path: Where the text is from, named in any warning.
        text: The file's contents.

    Returns:
        The definition, or None (with a warning) when the frontmatter is unusable.
    """
    try:
        meta, body = frontmatter.parse(text, LabelSafeLoader)
        raw_labels = meta.get("labels")
        # A bare string would load as one label per character, so refuse it.
        if raw_labels is not None and not isinstance(raw_labels, list):
            raise frontmatter.FrontmatterError("'labels' is not a list")
    except frontmatter.FrontmatterError as exc:
        logger.warning("classifier %s: skipped: %s", path, exc)
        return None
    labels = tuple(str(label) for label in (meta.get("labels") or ()))
    yes = meta.get("counts_as_yes")
    return ClassifierDef(
        name=str(meta.get("name") or path.stem),
        description=str(meta.get("description") or "").strip(),
        labels=labels,
        prompt=body.strip(),
        model=meta.get("model"),
        scores=_parse_scores(path, meta.get("scores"), labels),
        checks=_parse_checks(path, meta.get("checks")),
        counts_as_yes=yes if isinstance(yes, str) and yes in labels else None,
    )


def _parse_checks(path: Path, raw: object) -> tuple[Check, ...]:
    """Read ``checks``; one bad entry voids them all."""
    if raw is None:
        return ()
    try:
        return parse_checks(raw)
    except ValueError as exc:
        # Never the good ones alone: a typo would silently drop a safety check.
        # With none, ``Classifier.check`` raises and its caller fails closed.
        logger.error("classifier %s: checks unusable: %s", path, exc)
        return ()


def _parse_scores(path: Path, raw: object, labels: tuple[str, ...]) -> dict[str, float]:
    """Keep well-formed ``label: 0-1 number`` entries for declared labels only."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning("classifier %s: 'scores' is not a mapping; ignored", path)
        return {}
    scores: dict[str, float] = {}
    for key, value in raw.items():
        if (
            key in labels
            and isinstance(value, int | float)
            and not isinstance(value, bool)
            and 0 <= value <= 1
        ):
            scores[key] = float(value)
        else:
            logger.warning(
                "classifier %s: bad scores entry %r: %r; skipped", path, key, value
            )
    return scores


def validate(root: Path) -> list[str]:
    """Check the well-formedness of every classifier definition under a directory.

    Args:
        root: Directory of ``*.md`` definitions; ``README.md`` is skipped.

    Returns:
        One message per problem; empty means each file has YAML frontmatter with
        a non-empty name and description, a labels list or well-formed checks,
        and a non-empty body.
    """
    # The done-check calls this, so a bogus definition fails it.
    found: list[str] = []
    for path in _definition_files(root):
        found.extend(problems(path))
    return found


def problems(path: Path) -> list[str]:
    """Check one definition file's well-formedness.

    Args:
        path: The definition file.

    Returns:
        One message per problem; empty when the file is a usable definition.
    """
    try:
        meta, body = frontmatter.parse(path.read_text(), LabelSafeLoader)
    except (OSError, UnicodeDecodeError, frontmatter.FrontmatterError) as exc:
        return [f"{path}: {exc}"]
    found = frontmatter.common_problems(path, meta, body)
    labels, checks = meta.get("labels"), meta.get("checks")
    declared = labels if isinstance(labels, list) else []
    yes = meta.get("counts_as_yes")
    if yes is not None and yes not in declared:
        found.append(f"{path}: 'counts_as_yes' must be one of the labels")
    if checks is not None:
        found.extend(f"{path}: {problem}" for problem in check_problems(checks))
        if labels is None:
            return found
    if not isinstance(labels, list) or not labels:
        found.append(f"{path}: 'labels' must be a non-empty list")
    elif not all(isinstance(item, str) and item.strip() for item in labels):
        found.append(f"{path}: every label must be a non-empty string")
    found.extend(_validate_scores(path, meta.get("scores"), labels))
    return found


def _validate_scores(path: Path, scores: object, labels: object) -> list[str]:
    if scores is None:
        return []
    declared = labels if isinstance(labels, list) else []
    if not isinstance(scores, dict):
        return [f"{path}: 'scores' must be a mapping of label to 0-1 number"]
    problems = [
        f"{path}: scores key {k!r} is not a declared label"
        for k in scores
        if k not in declared
    ]
    problems += [
        f"{path}: scores value for {k!r} must be a number from 0 to 1"
        for k, v in scores.items()
        if isinstance(v, bool) or not isinstance(v, int | float) or not 0 <= v <= 1
    ]
    return problems
