"""Lay out the instance and keep its copies of core's own files current.

Skills, classifiers and agents are copied out of the checkout, since chief may edit
its own. Where the two directories are is :mod:`chief.home`'s.
"""

import contextlib
import json
import logging
import os
import shutil
import subprocess
from collections.abc import Collection
from pathlib import Path

from chief.classifier_files import (
    Record,
    differs_only_in_model,
    digest,
    edited,
    load_records,
    record_of,
    save_records,
    shipped_sources,
    take_new_checks,
    with_model_of,
    write,
)
from chief.gitrun import run_git
from chief.private_file import write_private
from chief.tools.nofollow import real_path

logger = logging.getLogger(__name__)

#: Bound on the local git reads seeding makes.
_GIT_TIMEOUT_SECONDS = 60.0

#: Tracked source dir in the checkout -> the instance dir it is copied into. The
#: classifiers are seeded by :func:`_seed_classifier`, which keeps their records.
_SEEDS = (
    ("core-skills", "skills"),
    ("core-agents", "agents"),
)

#: Instance files that were once tracked somewhere else too, so an unedited copy from
#: there is replaced like any other: instance path -> earlier paths in the checkout.
_MOVED = {
    # The soul package, before Soul was built in.
    "skills/soul/SKILL.md": ("packages/soul/skills/soul/SKILL.md",),
}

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
    notices: list[str] | None = None,
) -> list[str]:
    """Lay out the instance and copy in core's and the packages' files.

    An existing file may be chief's own edit, so it is overwritten only when it
    is byte for byte an older version core shipped: nobody edited that, and it
    goes on describing what core no longer does. A core file listed in
    ``_RETIRED`` is removed the same way; any other one core drops stays. A
    classifier is judged by its record of what core last laid down, and an
    edited one keeps its wording (see :func:`_seed_classifier`). A link in place of
    ``agents/`` is removed first, its target left as it is.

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
        notices: Gets what the owner should be told of.

    Returns:
        The instance-relative paths of the files copied or changed.
    """
    unlink_folder(home, Path("agents"), "agents", notices)
    for name, mode in (("data", 0o777), ("agents", 0o777), ("secrets", 0o700)):
        (home / name).mkdir(parents=True, exist_ok=True, mode=mode)
    seeded: list[str] = []
    for source_name, target_name in _SEEDS:
        _seed_tree(code, home, source_name, target_name, seeded)
    _seed_soul(code, home, seeded)
    records = load_records(home / "classifiers")
    loaded = dict(records)
    package_dirs = [code / "packages" / name for name in packages]
    # A package's file replaces core's of the same name, as the last one seeded.
    for name, (_, original) in shipped_sources(code, package_dirs).items():
        _seed_classifier(code, home, name, original, seeded, kept, records)
    if records != loaded:
        save_records(home / "classifiers", records)
    for source_name, target_name, relative in _RETIRED:
        _retire(code, home, source_name, target_name, relative, kept)
    return seeded


def unlink_folder(root: Path, name: Path, held: str, notices: list[str] | None) -> None:
    """Replace a symlink in place of one of the instance's folders with a folder.

    The folder it led to is left as it is.

    Args:
        root: The instance dir.
        name: The instance's folder.
        held: What the owner keeps in it, for the notice.
        notices: Gets what the owner should be told of.
    """
    folder = root / name
    if not folder.is_symlink():
        return
    target = json.dumps(str(real_path(folder)), ensure_ascii=False)
    logger.warning("%s was a symlink to %s; removed the link", folder, target)
    folder.unlink()
    folder.mkdir()
    if notices is not None:
        notices.append(
            f"{name} was a link to {target}. I removed the link, left that folder as "
            f"it was and made a real folder in its place. Copy your {held} back from "
            "there."
        )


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
    if _linked(home, target) or not target.is_file():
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
        if _linked(home, target):
            logger.warning("%s is reached through a link; not seeded", shipped_as)
            continue
        # Reading a pipe waits for a writer.
        if target.exists() and not target.is_file():
            logger.warning("%s is not a file; not seeded", shipped_as)
            continue
        if target.exists() and target.read_bytes() == original.read_bytes():
            continue
        # The second path is where these were tracked before the move.
        tracked = (
            f"{source_name}/{relative.as_posix()}",
            shipped_as,
            *_MOVED.get(shipped_as, ()),
        )
        if target.exists() and not _shipped_before(code, target, *tracked):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        seeded.append(shipped_as)


def _seed_soul(code: Path, home: Path, seeded: list[str]) -> None:
    """Write the starter Soul where there is none.

    Soul is the owner's and chief's to change, so unlike core's other files
    whatever is there stays: an older starter, or an empty file for no Soul.
    A failure is logged and boot goes on without a Soul.
    """
    original = code / "core-memory" / "Soul.md"
    target = home / "data" / "memory" / "Soul.md"
    if not original.is_file() or os.path.lexists(target):
        return
    shipped_as = target.relative_to(home).as_posix()
    if _linked(home, target):
        logger.warning("%s is reached through a link; not seeded", shipped_as)
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Whole or not at all: half a file would be kept for good.
        write_private(target, original.read_bytes(), 0o600, follow_link=False)
    except OSError:
        logger.warning("%s could not be seeded", shipped_as, exc_info=True)
        return
    seeded.append(shipped_as)


def _linked(home: Path, target: Path) -> bool:
    """Tell whether a link stands between ``home`` and ``target``, or at it."""
    return real_path(target) != real_path(home) / target.relative_to(home)


def _seed_classifier(
    code: Path,
    home: Path,
    name: str,
    original: Path,
    seeded: list[str],
    kept: list[tuple[str, Path | None]] | None,
    records: dict[str, Record],
) -> None:
    """Lay one of core's or a package's classifier files into the instance.

    A copy that still holds the wording chief last laid down is replaced, keeping
    its own ``model:`` line. An edited copy keeps its wording and gains the checks
    core has added since; those stay in its record as ``added`` until the owner
    settles them. It is reported in ``kept`` only when core has shipped wording the
    copy does not have yet. With no record of the copy, git says whether it is an
    old shipped version. A copy that is not UTF-8 is an edit, left as it is.
    """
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
    try:
        held: str | None = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        held = None
    # A model of the owner's alone is no edit: the wording is current.
    if held is not None and digest(held) == digest(shipped):
        records[name] = record_of(shipped)
        return
    tracked = (original.relative_to(code).as_posix(), instance_path)
    unedited = held is not None and (
        not edited(held, record)
        if record is not None
        else _shipped_before(code, target, *tracked, any_model=True)
    )
    if held is not None and unedited:
        write(target, with_model_of(held, shipped))
        seeded.append(instance_path)
        records[name] = record_of(shipped)
        return
    if kept is not None and (record is None or record.digest != digest(shipped)):
        kept.append((instance_path, original))
    if held is None:
        logger.warning(
            "%s is not UTF-8, so it is kept and core's checks are not added",
            instance_path,
        )
        return
    try:
        taken_text, taken = take_new_checks(held, shipped, record)
    except ValueError as exc:
        # Left for the next boot, once the owner has fixed the file. The text, not the
        # exception: a log that keeps the exception keeps its frames, and with them
        # the boot's instance lock.
        logger.warning(
            "%s: core's new checks were not added: %s", instance_path, str(exc)
        )
        return
    if taken_text != held:
        write(target, taken_text)
        seeded.append(instance_path)
    records[name] = taken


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
