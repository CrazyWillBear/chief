"""Lay out the instance and keep its copies of core's own files current.

Skills, classifiers and agents are copied out of the checkout, since chief may edit
its own. Where the two directories are is :mod:`chief.home`'s.
"""

import contextlib
import re
import shutil
import subprocess
from collections.abc import Collection
from pathlib import Path

from chief.gitrun import run_git

#: Bound on the local git reads seeding makes.
_GIT_TIMEOUT_SECONDS = 60.0

#: Tracked source dir in the checkout -> the instance dir it is copied into.
_SEEDS = (
    ("core-skills", "skills"),
    ("core-classifiers", "classifiers"),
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
    """Lay out the instance and copy in core's and the packages' classifiers.

    An existing file may be chief's own edit, so it is overwritten only when it
    is byte for byte an older version core shipped: nobody edited that, and it
    goes on describing what core no longer does. A core file listed in
    ``_RETIRED`` is removed the same way; any other one core drops stays. In a
    classifier a ``model:`` line of its own is no edit, and outlives the update.

    Args:
        code: The checkout holding the source copies.
        home: The instance directory.
        packages: Bundled packages installed here; their ``classifiers/`` are
            seeded like core's.
        kept: Collects ``(instance-relative path, shipped copy)`` for each
            package classifier left alone because it was edited, and
            ``(instance-relative path, None)`` for each retired core file left
            alone for the same reason: "no longer shipped". None skips the
            report.

    Returns:
        The instance-relative paths of the files copied.
    """
    for name, mode in (("data", 0o777), ("agents", 0o777), ("secrets", 0o700)):
        (home / name).mkdir(parents=True, exist_ok=True, mode=mode)
    seeded: list[str] = []
    for source_name, target_name in _SEEDS:
        _seed_tree(code, home, source_name, target_name, seeded, None)
    for name in packages:
        _seed_tree(
            code, home, f"packages/{name}/classifiers", "classifiers", seeded, kept
        )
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
    code: Path,
    home: Path,
    source_name: str,
    target_name: str,
    seeded: list[str],
    kept: list[tuple[str, Path | None]] | None,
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
        classifier = target_name == "classifiers"
        own_model = False
        if target.exists() and not _shipped_before(code, target, *tracked):
            # A ``model:`` of its own alone is not an edit: the prompt is current.
            if classifier and _differs_only_in_model(
                target, original.read_text(encoding="utf-8")
            ):
                continue
            own_model = classifier and _shipped_before(
                code, target, *tracked, any_model=True
            )
            if not own_model:
                if kept is not None:
                    kept.append((shipped_as, original))
                continue
        if target.exists() and classifier:
            held = target.read_text(encoding="utf-8")
            text = original.read_text(encoding="utf-8")
            # Where core shipped the copy as it is, a model core names now wins.
            if own_model or not _split_model(text)[1]:
                text = _with_model_of(held, text)
            if text != held:
                target.write_text(text, encoding="utf-8")
                seeded.append(shipped_as)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        seeded.append(shipped_as)


_MODEL_LINE = re.compile(r"^model:.*\n?", re.MULTILINE)
_FRONTMATTER_END = "\n---\n"


def _split_model(text: str) -> tuple[str, str, str]:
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


def _with_model_of(held: str, shipped: str) -> str:
    """Give a shipped version the held copy's ``model:`` line, or its lack of one.

    The owner may have written that line, or an install for them, and changing it
    would change who answers without a word.
    """
    head, _, rest = _split_model(shipped)
    # Without frontmatter there is nowhere to put it.
    return head + _split_model(held)[1] + rest if rest else shipped


def _differs_only_in_model(copy: Path, shipped: str) -> bool:
    """Tell whether a copy is a shipped text but for its ``model:`` line."""
    try:
        held = copy.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    return _split_model(held)[::2] == _split_model(shipped)[::2]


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
            text is not None and _differs_only_in_model(copy, text)
            for text in (git("cat-file", "blob", sha) for sha in shipped)
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
