"""Lay out the instance and keep its copies of core's own files current.

Skills, classifiers and agents are copied out of the checkout, since chief may edit
its own. Where the two directories are is :mod:`chief.home`'s.
"""

import contextlib
import logging
import shutil
import subprocess
from collections.abc import Collection
from pathlib import Path

from chief.classifier_files import (
    Record,
    add_new_checks,
    differs_only_in_model,
    digest,
    edited,
    load_records,
    record_of,
    save_records,
    with_model_of,
)
from chief.gitrun import run_git

logger = logging.getLogger(__name__)

#: Bound on the local git reads seeding makes.
_GIT_TIMEOUT_SECONDS = 60.0

#: Tracked source dir in the checkout -> the instance dir it is copied into. The
#: classifiers are seeded by :func:`_seed_classifiers`, which keeps their records.
_SEEDS = (
    ("core-skills", "skills"),
    ("core-agents", "agents"),
)

#: Core files no longer shipped, to remove from the instance when unedited:
#: (source dir, instance dir, path under both).
_RETIRED = (
    # Replaced by the ``squads`` skill.
    ("core-skills", "skills", "swarm/SKILL.md"),
)


def seed_instance(
    code: Path,
    home: Path,
    packages: Collection[str] = (),
    kept: list[tuple[str, Path | None]] | None = None,
) -> list[str]:
    """Lay out the instance and copy in core's and the packages' files.

    An existing file may be chief's own edit, so it is overwritten only when it
    is byte for byte an older version core shipped: nobody edited that, and it
    goes on describing what core no longer does. A core file listed in
    ``_RETIRED`` is removed the same way; any other one core drops stays. A
    classifier is judged by its record of what core last laid down, and an
    edited one keeps its wording (see :func:`_seed_classifier`).

    Args:
        code: The checkout holding the source copies.
        home: The instance directory.
        packages: Bundled packages installed here; their ``classifiers/`` are
            seeded like core's.
        kept: Collects ``(instance-relative path, shipped copy)`` for each
            classifier left with the owner's wording because it was edited, and
            ``(instance-relative path, None)`` for each retired core file left
            alone for the same reason: "no longer shipped". None skips the
            report.

    Returns:
        The instance-relative paths of the files copied or changed.
    """
    for name, mode in (("data", 0o777), ("agents", 0o777), ("secrets", 0o700)):
        (home / name).mkdir(parents=True, exist_ok=True, mode=mode)
    seeded: list[str] = []
    for source_name, target_name in _SEEDS:
        _seed_tree(code, home, source_name, target_name, seeded)
    records = load_records(home)
    loaded = dict(records)
    folders = [code / "core-classifiers"]
    folders += [code / "packages" / name / "classifiers" for name in packages]
    for folder in folders:
        _seed_classifiers(code, home, folder, seeded, kept, records)
    if records != loaded:
        save_records(home, records)
    for source_name, target_name, relative in _RETIRED:
        _retire(code, home, source_name, target_name, relative, kept)
    return seeded


def _retire(
    code: Path,
    home: Path,
    source_name: str,
    target_name: str,
    relative: str,
    kept: list[tuple[str, Path | None]] | None,
) -> None:
    """Remove an instance copy of a core file core no longer ships, if unedited."""
    target = home / target_name / relative
    if not target.is_file():
        return
    shipped_as = f"{target_name}/{relative}"
    if not _shipped_before(code, target, f"{source_name}/{relative}", shipped_as):
        if kept is not None:
            kept.append((shipped_as, None))
        return
    target.unlink()
    # The folder may hold the owner's own files; then it stays.
    with contextlib.suppress(OSError):
        target.parent.rmdir()


def _seed_tree(
    code: Path, home: Path, source_name: str, target_name: str, seeded: list[str]
) -> None:
    """Copy a checkout dir's files into the instance where missing or stale.

    A checkout dir that is not there seeds nothing.
    """
    source = code / source_name
    # File by file: a skill dir that lost its SKILL.md still needs seeding.
    for original in sorted(source.rglob("*")):
        relative = original.relative_to(source)
        # The top-level README documents the source side only.
        if not original.is_file() or relative == Path("README.md"):
            continue
        target = home / target_name / relative
        shipped_as = f"{target_name}/{relative.as_posix()}"
        if target.exists() and target.read_bytes() == original.read_bytes():
            continue
        # The second path is where these were tracked before the move.
        tracked = (f"{source_name}/{relative.as_posix()}", shipped_as)
        if target.exists() and not _shipped_before(code, target, *tracked):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        seeded.append(shipped_as)


def _seed_classifiers(
    code: Path,
    home: Path,
    folder: Path,
    seeded: list[str],
    kept: list[tuple[str, Path | None]] | None,
    records: dict[str, Record],
) -> None:
    """Seed the classifier files in one folder; see :func:`_seed_classifier`.

    A folder that is not there seeds nothing.
    """
    for original in sorted(folder.glob("*.md")):
        if original.name != "README.md":
            _seed_classifier(code, home, original, seeded, kept, records)


def _seed_classifier(
    code: Path,
    home: Path,
    original: Path,
    seeded: list[str],
    kept: list[tuple[str, Path | None]] | None,
    records: dict[str, Record],
) -> None:
    """Lay one of core's or a package's classifier files into the instance.

    A copy that still holds the wording chief last laid down is replaced, keeping
    its own ``model:`` line. An edited copy keeps its wording: it gains the checks
    core has added since, and is reported in ``kept``. With no record of the copy,
    git says whether it is an old shipped version.
    """
    name = original.name
    instance_path = f"classifiers/{name}"
    target = home / instance_path
    shipped = original.read_text(encoding="utf-8")
    record = records.get(name)
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        seeded.append(instance_path)
        records[name] = record_of(shipped)
        return
    held = target.read_text(encoding="utf-8")
    # A model of the owner's alone is no edit: the wording is current.
    if digest(held) == digest(shipped):
        records[name] = record_of(shipped)
        return
    tracked = (original.relative_to(code).as_posix(), instance_path)
    unedited = (
        not edited(held, record)
        if record is not None
        else _shipped_before(code, target, *tracked, any_model=True)
    )
    if unedited:
        target.write_text(with_model_of(held, shipped), encoding="utf-8")
        seeded.append(instance_path)
        records[name] = record_of(shipped)
        return
    if kept is not None:
        kept.append((instance_path, original))
    seen = record.checks if record is not None else ()
    try:
        new = add_new_checks(held, shipped, seen=seen)
    except ValueError as exc:
        # Left for the next boot, once the owner has fixed the file. The text, not the
        # exception: a log that keeps the exception keeps its frames, and with them
        # the boot's instance lock.
        logger.warning(
            "%s: core's new checks were not added: %s", instance_path, str(exc)
        )
        return
    if new != held:
        target.write_text(new, encoding="utf-8")
        seeded.append(instance_path)
    records[name] = Record(
        digest=record.digest if record is not None else "",
        checks=tuple(dict.fromkeys((*seen, *record_of(shipped).checks))),
    )


def _shipped_before(
    code: Path, copy: Path, *paths: str, any_model: bool = False
) -> bool:
    """Tell whether a file is a version the checkout once tracked at ``paths``.

    With ``any_model``, one that differs in its ``model:`` line alone counts too.
    False when git cannot say, so the copy is kept.
    """

    def git(*args: str) -> str | None:
        ran = run_git(code, *args, timeout=_GIT_TIMEOUT_SECONDS, isolated=True)
        return None if ran.returncode else ran.stdout

    log = ("log", "--full-history", "-m", "--raw", "--no-abbrev", "--no-renames")
    try:
        blob = git("hash-object", "--no-filters", str(copy.absolute()))
        history = git(*log, "--format=", "--", *paths)
        if blob is None or history is None:
            return False
        # ``:<mode> <mode> <old blob> <new blob> <status>\t<path>``
        shipped = {line.split()[3] for line in history.splitlines() if line}
        if blob.strip() in shipped:
            return True
        # A removal's blob is all zeros, which git has no text for.
        return any_model and any(
            text is not None and differs_only_in_model(copy, text)
            for text in (git("cat-file", "blob", sha) for sha in shipped)
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
