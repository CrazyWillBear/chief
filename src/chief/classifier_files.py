"""The owner's classifier files: their wording, what core shipped, and kept copies.

A classifier file is core's text copied into the instance. Its frontmatter can be
edited, so this module edits it through ruamel (comments kept) and checks that the
result reads back as meant. ``.chief-shipped.json`` beside the files records what
chief last laid down, so an owner's edit is told from a shipped one. Every function
takes the classifiers folder itself, which is where the registry reads.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ruamel.yaml.comments import CommentedMap

from chief import frontmatter
from chief.classifier_defs import ClassifierRegistry, LabelSafeLoader, parse_definition
from chief.config.write import edit_yaml, pinned, round_trip
from chief.home import code_dir
from chief.pkg import CLONED_PACKAGES_DIR, Package, PackageLibrary
from chief.private_file import write_private
from chief.registry_apply import INSTALLED_REGISTRY, load_installed

logger = logging.getLogger(__name__)

RECORDS = ".chief-shipped.json"
#: Where an owner's replaced wording goes; the registry reads only the top level.
KEPT = "kept"
_MODE = 0o600
_ENCODING = "utf-8"
# A file the owner left in another encoding must still round-trip byte for byte.
_ERRORS = "surrogateescape"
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
        wrote: The digest of the text the page last wrote; "" when it never did.
            A file that differs from it was changed by hand.
        added: The checks core added to the copy and the owner has not yet settled.
        seen: Those of ``added`` the page has stopped pointing out. ``added`` keeps
            them, so the notice already told about the copy does not come again.
    """

    digest: str
    checks: tuple[str, ...] = ()
    wrote: str = ""
    added: tuple[str, ...] = ()
    seen: tuple[str, ...] = ()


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
    return hashlib.sha256(_encode(text)).hexdigest()


def read(path: Path) -> str:
    """Read a classifier file's text; bytes that are not UTF-8 are kept as they are."""
    return path.read_text(encoding=_ENCODING, errors=_ERRORS)


def load_records(folder: Path) -> dict[str, Record]:
    """Read the record of what core shipped, by file name; none if there is none.

    A record that cannot be read is logged and treated as none, so every copy then
    counts as edited: an owner's copy is kept rather than overwritten.
    """
    path = folder / RECORDS
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding=_ENCODING))
        return {
            name: Record(
                digest=entry["digest"],
                checks=tuple(entry.get("checks", ())),
                wrote=entry.get("wrote", ""),
                added=tuple(entry.get("added", ())),
                seen=tuple(entry.get("seen", ())),
            )
            for name, entry in raw.items()
        }
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning(
            "%s is unreadable, so every copy counts as edited: %s", path, exc
        )
        return {}


def save_records(folder: Path, records: Mapping[str, Record]) -> None:
    """Write the record of what core shipped, by file name."""
    body = {name: _entry(record) for name, record in records.items()}
    write(folder / RECORDS, json.dumps(body, indent=2, sort_keys=True) + "\n")


def _entry(record: Record) -> dict[str, Any]:
    entry: dict[str, Any] = {"digest": record.digest, "checks": list(record.checks)}
    if record.wrote:
        entry["wrote"] = record.wrote
    if record.added:
        entry["added"] = list(record.added)
    if record.seen:
        entry["seen"] = list(record.seen)
    return entry


def keep_record(folder: Path, name: str, record: Record) -> None:
    """Set one classifier's record, leaving the others as they are."""
    records = load_records(folder)
    records[name] = record
    save_records(folder, records)


def see_added(folder: Path, name: str) -> None:
    """Stop pointing out the checks core added to one copy; they go on running."""
    record = load_records(folder).get(name)
    if record is not None:
        keep_record(folder, name, replace(record, seen=record.added))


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
        held = copy.read_text(encoding=_ENCODING)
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
        ValueError: When the text has no frontmatter, ruamel can't load what PyYAML
            can (a repeated key, for one), or the result does not read back as the
            mapping ``change`` made; the file is not to be written.
    """
    frontmatter.parse(text, LabelSafeLoader)
    _, head, body = text.split("---", 2)
    # ruamel's constructors leak many error types, as PyYAML's do in frontmatter.parse.
    try:
        expected = round_trip(_INDENT).load(head) or CommentedMap()
    except Exception as exc:
        why = getattr(exc, "problem", None) or exc
        raise ValueError(f"its frontmatter can't be edited: {why}") from exc
    change(expected)
    out = "---\n" + edit_yaml(head, change, indent=_INDENT) + "---" + body
    if frontmatter.parse(out, LabelSafeLoader)[0] != expected:
        raise ValueError("the edited frontmatter would not read back as written")
    return out


def with_body(text: str, body: str) -> str:
    """Replace a classifier's body; the frontmatter's bytes are kept as they are.

    Args:
        text: The classifier file's text.
        body: The new body. It is put on its own lines, ending in one newline: a
            body on the closing ``---`` line would hide the frontmatter's end.

    Raises:
        ValueError: When the result does not read back with that body.
    """
    frontmatter.parse(text, LabelSafeLoader)
    _, _, rest = text.split("---", 2)
    body = "\n" + body.strip("\n") + "\n"
    out = text[: len(text) - len(rest)] + body
    if frontmatter.parse(out, LabelSafeLoader)[1] != body:
        raise ValueError("the new body would not read back as written")
    return out


def check_names(text: str) -> tuple[str, ...]:
    """The names of a classifier file's checks, in order."""
    return tuple(check["name"] for check in _checks_of(text))


def add_new_checks(text: str, shipped: str, seen: Collection[str] = ()) -> str:
    """Add the checks core ships that the copy lacks, at the end of its checks.

    A check the copy already has, under the same name, keeps the owner's wording.
    A check named in ``seen`` was shipped before and is not added again, though the
    owner may have deleted it.

    Raises:
        ValueError: When the copy's ``checks`` is not a list, so nothing can be
            added to it; the file is left as it was.
    """
    have = set(check_names(text)) | set(seen)
    new = [check for check in _checks_of(shipped) if check["name"] not in have]
    if not new:
        return text

    def change(document: CommentedMap) -> None:
        if document.get("checks") is None:
            document["checks"] = []
        elif not isinstance(document["checks"], list):
            raise ValueError("its checks are not a list, so core's cannot be added")
        document["checks"].extend(pinned(check) for check in new)

    return rewrite(text, change)


def take_new_checks(
    text: str, shipped: str, record: Record | None
) -> tuple[str, Record]:
    """Add core's new checks to a copy, and say what was added in its record.

    Args:
        text: The owner's copy.
        shipped: Core's text for it.
        record: The copy's record, if it has one.

    Returns:
        The copy's new text and its record: the checks core has shipped, the names
        added now appended to ``added``, and the rest kept.

    Raises:
        ValueError: When the copy's checks cannot take them; see :func:`add_new_checks`.
    """
    base = record or Record(digest="")
    new_text = add_new_checks(text, shipped, seen=base.checks)
    before = set(check_names(text))
    added = [name for name in check_names(new_text) if name not in before]
    return new_text, replace(
        base,
        checks=tuple(dict.fromkeys((*base.checks, *check_names(shipped)))),
        added=tuple(dict.fromkeys((*base.added, *added))),
    )


def keep_copy(
    folder: Path, name: str, text: str, *, now: datetime | None = None
) -> Path:
    """Keep an owner's copy under ``kept``, stamped with the UTC time.

    A second copy in the same second gets a counter, so none is overwritten.
    """
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem = Path(name).stem
    path = folder / KEPT / f"{stem}.{stamp}.md"
    count = 1
    while path.exists():
        count += 1
        path = folder / KEPT / f"{stem}.{stamp}-{count}.md"
    write(path, text)
    return path


def restore(
    folder: Path, name: str, shipped: str, *, now: datetime | None = None
) -> Path | None:
    """Lay down core's text for a classifier, keeping the owner's copy first.

    The owner's ``model:`` line stays, unless it would stop the file from loading.
    The owner's wording is kept under ``kept`` unless it already matches the shipped
    text.

    Returns:
        The kept copy's path, or None when there was nothing to keep.
    """
    path = folder / name
    held = read(path) if path.is_file() else None
    kept = None
    if held is not None and digest(held) != digest(shipped):
        kept = keep_copy(folder, name, held, now=now)
    text = shipped if held is None else with_model_of(held, shipped)
    if held is not None and parse_definition(path, text) is None:
        text = "".join(split_model(shipped)[::2])
    write(path, text)
    keep_record(folder, name, record_of(shipped))
    return kept


def keep_mine(folder: Path, name: str, shipped: str) -> None:
    """Keep the owner's copy as it is, and take ``shipped`` as the one it differs from.

    Core's new checks are still added, since a safety check must run. The copy stops
    counting as shipped-on-record for this version, so no notice for it is due again
    until core ships another.
    """
    path = folder / name
    text = read(path)
    new_text, taken = take_new_checks(text, shipped, load_records(folder).get(name))
    if new_text != text:
        write(path, new_text)
    keep_record(
        folder,
        name,
        replace(
            taken, digest=digest(shipped), wrote=digest(new_text), added=(), seen=()
        ),
    )


def remove(folder: Path, name: str, *, now: datetime | None = None) -> Path:
    """Delete a classifier file, keeping its text under ``kept`` first.

    Returns:
        The kept copy's path.
    """
    path = folder / name
    kept = keep_copy(folder, name, read(path), now=now)
    path.unlink()
    records = load_records(folder)
    if records.pop(name, None) is not None:
        save_records(folder, records)
    return kept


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


def create_text(folder: Path, name: str, text: str) -> None:
    """Write a new owner-made classifier file, refusing a name that is taken.

    Raises:
        ValueError: When a file or a link already has that name.
    """
    path = folder / name
    if path.exists() or path.is_symlink():
        raise ValueError(f"{name} already exists")
    write(path, text)
    keep_record(folder, name, Record(digest="", wrote=digest(text)))


def save_text(
    folder: Path,
    name: str,
    text: str,
    *,
    version: str,
    shipped: str | None = None,
) -> None:
    """Write an owner's edited classifier, if it is still the version they edited.

    Args:
        folder: The classifiers folder.
        name: The file's name.
        text: The new text.
        version: The :func:`version_of` the owner's copy had when they began.
        shipped: Core's text for the file, if it ships one; a copy with no record
            that matches it is then taken as core's.

    Raises:
        ValueError: When ``version`` is missing, or the text is not a classifier.
        StaleVersion: When the file is gone or has changed since ``version``.
    """
    if not version:
        raise ValueError("a save must say which version of the classifier it edits")
    path = folder / name
    held = read(path) if path.is_file() else None
    if held is None or version_of(held) != version:
        raise StaleVersion(f"{name} changed since it was loaded")
    if parse_definition(path, text) is None:
        raise ValueError(f"{name} would not be a valid classifier")
    write(path, text)
    record = load_records(folder).get(name)
    if record is None:
        record = Record(digest="")
        if shipped is not None and digest(held) == digest(shipped):
            record = record_of(shipped)
    keep_record(folder, name, replace(record, wrote=digest(text)))


def shipped_sources(
    code: Path, package_dirs: Iterable[Path]
) -> dict[str, tuple[str, Path]]:
    """Map each classifier core or an installed package ships to its source file.

    Args:
        code: The checkout, whose ``core-classifiers`` folder core's files are in.
        package_dirs: Each installed package's folder, whose ``classifiers`` folder
            its files are in.

    Returns:
        ``{file name: (origin, path)}``, the origin being ``"chief"`` or the package's
        folder name. ``README.md`` is left out.
    """
    sources = [("chief", code / "core-classifiers")]
    sources += [(package.name, package / "classifiers") for package in package_dirs]
    found: dict[str, tuple[str, Path]] = {}
    for origin, folder in sources:
        for path in sorted(folder.glob("*.md")):
            if path.name != "README.md":
                found[path.name] = (origin, path)
    return found


def installed_sources(
    code: Path, packages: Iterable[Package], installed: Path
) -> dict[str, tuple[str, Path]]:
    """Map each classifier core or an installed package ships to its source file.

    Args:
        code: The checkout, as for :func:`shipped_sources`.
        packages: Every package found; only those named in the installed registry count.
        installed: The installed-packages registry.

    Returns:
        As :func:`shipped_sources`, for core and the installed packages only.
    """
    names = load_installed(installed)
    return shipped_sources(code, [p.path for p in packages if p.name in names])


def instance_registry(
    folder: Path,
    packages_dir: Path,
    *,
    cloned: Path = CLONED_PACKAGES_DIR,
    installed: Path = INSTALLED_REGISTRY,
) -> ClassifierRegistry:
    """The registry of an instance's classifiers folder, knowing what ships.

    Args:
        folder: The classifiers folder.
        packages_dir: The bundled packages folder.
        cloned: The cloned packages folder.
        installed: The installed-packages registry.
    """
    packages = PackageLibrary((packages_dir, cloned))
    return ClassifierRegistry(
        folder,
        lambda: installed_sources(code_dir(), packages.scan(), installed),
    )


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
    return [
        check
        for check in checks
        if isinstance(check, dict)
        and isinstance(check.get("name"), str)
        and check["name"]
    ]


def _encode(text: str) -> bytes:
    return text.encode(_ENCODING, errors=_ERRORS)


def write(path: Path, text: str) -> None:
    """Write a classifier file privately, replacing a link rather than following it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, _encode(text), _MODE, follow_link=False)
