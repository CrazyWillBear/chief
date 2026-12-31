"""The owner's classifier files: their wording, what core shipped, and kept copies.

A classifier file is core's text copied into the instance. Its frontmatter can be
edited, so this module edits it through ruamel (comments kept) and checks that the
result reads back as meant. ``.chief-shipped.json`` beside the files records the
digest of what chief last laid down, so an owner's edit is told from a shipped one.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ruamel.yaml.comments import CommentedMap

from chief import frontmatter
from chief.classifier_defs import LabelSafeLoader, parse_definition
from chief.config.write import edit_yaml, pinned, round_trip
from chief.private_file import write_private

logger = logging.getLogger(__name__)

RECORDS = ".chief-shipped.json"
_MODE = 0o600
# The layout core ships: ``checks:`` with its items indented under it.
_INDENT = (2, 4, 2)
_MODEL_LINE = re.compile(r"^model:.*\n?", re.MULTILINE)
_FRONTMATTER_END = "\n---\n"


class StaleVersion(ValueError):
    """The classifier file changed since the owner's copy of it was loaded."""


@dataclass(frozen=True)
class Record:
    """What chief last laid down or accepted in one classifier file.

    Args:
        digest: The shipped wording's digest; "" for a copy with no shipped version
            on record, which then always counts as edited.
        checks: The names of the checks core has shipped into the copy, so one the
            owner deleted is not added back.
    """

    digest: str
    checks: tuple[str, ...] = ()


def record_of(shipped: str) -> Record:
    """The record for a copy that now holds core's ``shipped`` text."""
    return Record(digest=digest(shipped), checks=check_names(shipped))


def digest(text: str) -> str:
    """Hash a classifier's text, leaving out its ``model:`` line.

    An owner's model is no edit to the wording, so it does not count against a
    shipped copy.
    """
    return hashlib.sha256(repr(split_model(text)[::2]).encode()).hexdigest()


def version_of(text: str) -> str:
    """Hash a classifier's whole text, model line and all, for a save to name."""
    return hashlib.sha256(text.encode()).hexdigest()


def load_records(home: Path) -> dict[str, Record]:
    """Read the record of what core shipped, by file name; none if there is none.

    A record that cannot be read is logged and treated as none, so every copy then
    counts as edited: an owner's copy is kept rather than overwritten.
    """
    path = _dir(home) / RECORDS
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {
            name: Record(digest=entry["digest"], checks=tuple(entry.get("checks", ())))
            for name, entry in raw.items()
        }
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning(
            "%s is unreadable, so every copy counts as edited: %s", path, exc
        )
        return {}


def save_records(home: Path, records: Mapping[str, Record]) -> None:
    """Write the record of what core shipped, by file name."""
    body = {
        name: {"digest": record.digest, "checks": list(record.checks)}
        for name, record in records.items()
    }
    _write(_dir(home) / RECORDS, json.dumps(body, indent=2, sort_keys=True) + "\n")


def edited(text: str, record: Record | None) -> bool:
    """Tell whether a copy's wording differs from what chief last laid down.

    With no record there is nothing to tell it by, so the copy counts as edited.
    """
    return record is None or digest(text) != record.digest


def split_model(text: str) -> tuple[str, str, str]:
    """Split a file around its frontmatter's first ``model:`` line.

    Returns:
        The rest of the frontmatter, that line ("" for none), and what follows from
        the frontmatter's end on.
    """
    head, end, body = text.partition(_FRONTMATTER_END)
    if not end:
        return text, "", ""
    head += "\n"
    line = _MODEL_LINE.search(head)
    rest = _MODEL_LINE.sub("", head, count=1)
    return rest, line[0] if line else "", end[1:] + body


def with_model_of(held: str, shipped: str) -> str:
    """Give a shipped version the held copy's ``model:`` line, or its lack of one.

    The owner may have written that line, or an install for them, and changing it
    would change who answers without a word.
    """
    head, _, rest = split_model(shipped)
    # Without frontmatter there is nowhere to put it.
    return head + split_model(held)[1] + rest if rest else shipped


def differs_only_in_model(copy: Path, shipped: str) -> bool:
    """Tell whether a copy is a shipped text but for its ``model:`` line."""
    try:
        held = copy.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    return split_model(held)[::2] == split_model(shipped)[::2]


def rewrite(text: str, change: Callable[[CommentedMap], None]) -> str:
    """Edit a classifier's frontmatter through ``change``; the body is kept as it is.

    Args:
        text: The classifier file's text.
        change: Edits the frontmatter mapping in place. Strings it sets must be
            quoted with :func:`chief.config.write.pinned` where YAML would read
            them as another type.

    Returns:
        The new text, with the owner's comments in the frontmatter kept.

    Raises:
        ValueError: When the text has no frontmatter, or the result does not read
            back as the mapping ``change`` made; the file is not to be written.
    """
    frontmatter.parse(text, LabelSafeLoader)
    _, head, body = text.split("---", 2)
    expected = round_trip(_INDENT).load(head) or CommentedMap()
    change(expected)
    out = "---\n" + edit_yaml(head, change, indent=_INDENT) + "---" + body
    if frontmatter.parse(out, LabelSafeLoader)[0] != expected:
        raise ValueError("the edited frontmatter would not read back as written")
    return out


def check_names(text: str) -> tuple[str, ...]:
    """The names of a classifier file's checks, in order."""
    return tuple(check["name"] for check in _checks_of(text))


def add_new_checks(text: str, shipped: str, seen: Collection[str] = ()) -> str:
    """Add the checks core ships that the copy lacks, at the end of its checks.

    A check the copy already has, under the same name, keeps the owner's wording.
    A check named in ``seen`` was shipped before and is not added again, though the
    owner may have deleted it.
    """
    have = set(check_names(text)) | set(seen)
    new = [check for check in _checks_of(shipped) if check["name"] not in have]
    if not new:
        return text

    def change(document: CommentedMap) -> None:
        if document.get("checks") is None:
            document["checks"] = []
        document["checks"].extend(pinned(check) for check in new)

    return rewrite(text, change)


def keep_copy(home: Path, name: str, text: str, *, now: datetime | None = None) -> Path:
    """Keep an owner's copy under ``classifiers/kept``, stamped with the UTC time.

    A second copy in the same second gets a counter, so none is overwritten.
    """
    folder = _dir(home) / "kept"
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem = Path(name).stem
    path = folder / f"{stem}.{stamp}.md"
    count = 1
    while path.exists():
        count += 1
        path = folder / f"{stem}.{stamp}-{count}.md"
    _write(path, text)
    return path


def restore(
    home: Path, name: str, shipped: str, *, now: datetime | None = None
) -> Path | None:
    """Lay down core's text for a classifier, keeping the owner's copy first.

    The owner's ``model:`` line stays. The owner's wording is kept under ``kept``
    unless it already matches the shipped text.

    Returns:
        The kept copy's path, or None when there was nothing to keep.
    """
    path = _dir(home) / name
    held = path.read_text(encoding="utf-8") if path.is_file() else None
    kept = None
    if held is not None and digest(held) != digest(shipped):
        kept = keep_copy(home, name, held, now=now)
    _write(path, shipped if held is None else with_model_of(held, shipped))
    keep_record(home, name, record_of(shipped))
    return kept


def keep_mine(home: Path, name: str, shipped: str) -> None:
    """Keep the owner's copy as it is, and take ``shipped`` as the one it differs from.

    The copy stops counting as shipped-on-record for this version, so no notice for
    it is due again until core ships another.
    """
    keep_record(home, name, record_of(shipped))


def keep_record(home: Path, name: str, record: Record) -> None:
    """Set one classifier's record, leaving the others as they are."""
    records = load_records(home)
    records[name] = record
    save_records(home, records)


def custom_text(meta: Mapping[str, Any], body: str) -> str:
    """Build a classifier file from its frontmatter values and body.

    Every frontmatter value is quoted where YAML could read it as another type.

    Raises:
        ValueError: When a name, description or body is missing, or the text does
            not read back as the values given.
    """
    problems = frontmatter.common_problems(Path("classifier"), dict(meta), body)
    if problems:
        raise ValueError("; ".join(problems))
    quoted = {key: pinned(value) for key, value in meta.items()}
    head = edit_yaml("", lambda document: document.update(quoted), indent=_INDENT)
    text = f"---\n{head}---\n{body}"
    if frontmatter.parse(text, LabelSafeLoader)[0] != dict(meta):
        raise ValueError("the classifier would not read back as written")
    return text


def save_text(home: Path, name: str, text: str, *, version: str) -> None:
    """Write an owner's edited classifier, if it is still the version they edited.

    Raises:
        ValueError: When ``version`` is missing, or the text is not a classifier.
        StaleVersion: When the file is gone or has changed since ``version``.
    """
    if not version:
        raise ValueError("a save must say which version of the classifier it edits")
    path = _dir(home) / name
    held = path.read_text(encoding="utf-8") if path.is_file() else None
    if held is None or version_of(held) != version:
        raise StaleVersion(f"{name} changed since it was loaded")
    if parse_definition(path, text) is None:
        raise ValueError(f"{name} would not be a valid classifier")
    _write(path, text)


def _checks_of(text: str) -> list[dict[str, Any]]:
    """The named checks in a classifier file's frontmatter; others are ignored.

    A file with no readable frontmatter has none here; :func:`rewrite` is what
    refuses to edit such a file.
    """
    try:
        checks = frontmatter.parse(text, LabelSafeLoader)[0].get("checks")
    except frontmatter.FrontmatterError:
        return []
    if not isinstance(checks, list):
        return []
    return [check for check in checks if isinstance(check, dict) and check.get("name")]


def _dir(home: Path) -> Path:
    return home / "classifiers"


def _write(path: Path, text: str) -> None:
    """Write a classifier file private, replacing a link rather than following it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, text.encode("utf-8"), _MODE, follow_link=False)
