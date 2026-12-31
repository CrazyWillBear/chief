"""The two directories chief is made of: the code checkout and the instance.

The instance (config, secrets, data, skills, agents, classifiers) lives in
``~/.chief``, or ``CHIEF_HOME``. Every ``chief`` process enters it first, so
instance paths stay relative; only code-owned files are anchored to the
checkout.
"""

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import Collection, Mapping
from pathlib import Path

from chief.gitrun import run_git

HOME_ENV = "CHIEF_HOME"
#: The instance directory's name under the home of the account chief runs as.
INSTANCE_DIRNAME = ".chief"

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


def chief_home(environ: Mapping[str, str] = os.environ) -> Path:
    """Locate the instance directory.

    Args:
        environ: The environment naming it.

    Returns:
        ``CHIEF_HOME`` when set, else ``~/.chief``, as an absolute path.
    """
    return (
        Path(environ.get(HOME_ENV) or f"~/{INSTANCE_DIRNAME}").expanduser().absolute()
    )


def instance_id(home: Path) -> str:
    """Name an instance without saying where it is, to tell two on one machine apart.

    Args:
        home: The instance directory.

    Returns:
        A short hash of its real path.
    """
    return hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:16]


def code_dir() -> Path:
    """Locate the checkout chief runs from."""
    return Path(__file__).resolve().parents[2]


def enter_home() -> Path:
    """Make the instance directory this process's working directory.

    Child processes inherit ``CHIEF_HOME``, and ``CHIEF_CODE`` to name the
    checkout in ``uv run --project "$CHIEF_CODE" …``. Not ``UV_PROJECT``: that
    would repoint ``uv`` in every other project chief works in.

    Returns:
        The instance directory, created if missing.
    """
    home = chief_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chdir(home)
    os.environ[HOME_ENV] = str(home)
    os.environ["CHIEF_CODE"] = str(code_dir())
    return home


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
    ``_RETIRED`` is removed the same way; any other one core drops stays. A
    classifier's ``model:`` line outlives a new version that names no model.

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
        if target.exists() and not _shipped_before(
            code,
            target,
            # The second path is where these were tracked before the move.
            f"{source_name}/{relative.as_posix()}",
            shipped_as,
        ):
            # A ``model:`` of its own alone is not an edit: the prompt is current.
            if not _differs_only_in_model(target, original) and kept is not None:
                kept.append((shipped_as, original))
            continue
        if target.exists() and target_name == "classifiers":
            held = target.read_text(encoding="utf-8")
            text = _keeping_model(held, original.read_text(encoding="utf-8"))
            if text != held:
                target.write_text(text, encoding="utf-8")
                seeded.append(shipped_as)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        seeded.append(shipped_as)


_MODEL_LINE = re.compile(r"^model:.*\n?", re.MULTILINE)
_FRONTMATTER_END = "\n---\n"


def _keeping_model(held: str, shipped: str) -> str:
    """Carry a held copy's ``model:`` line into a shipped version that names none.

    An install may have written that line for the owner where core shipped the same
    one, and dropping it would change who answers without a word.
    """
    head, end, body = shipped.partition(_FRONTMATTER_END)
    line = _MODEL_LINE.search(held.partition(_FRONTMATTER_END)[0] + "\n")
    if line is None or not end or _MODEL_LINE.search(head):
        return shipped
    return f"{head}\n{line[0]}{end[1:]}{body}"


def _differs_only_in_model(copy: Path, shipped: Path) -> bool:
    """Tell whether two classifier files differ only in their first ``model:`` line."""

    def unpinned(path: Path) -> str | None:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return None
        return _MODEL_LINE.sub("", text, count=1)

    text = unpinned(copy)
    return text is not None and text == unpinned(shipped)


def _shipped_before(code: Path, copy: Path, *paths: str) -> bool:
    """Tell whether a file is a version the checkout once tracked at ``paths``.

    False when git cannot say, so the copy is kept.
    """
    log = ("log", "--full-history", "-m", "--raw", "--no-abbrev", "--no-renames")
    try:
        blob, history = (
            run_git(code, *args, timeout=_GIT_TIMEOUT_SECONDS, isolated=True)
            for args in (
                ("hash-object", "--no-filters", str(copy.absolute())),
                (*log, "--format=", "--", *paths),
            )
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if blob.returncode or history.returncode:
        return False
    # ``:<mode> <mode> <old blob> <new blob> <status>\t<path>``
    return any(
        line.split()[3] == blob.stdout.strip()
        for line in history.stdout.splitlines()
        if line
    )
