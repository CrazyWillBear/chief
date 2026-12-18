"""The two directories chief is made of: the code checkout and the instance.

The instance (config, secrets, data, skills, agents, classifiers) lives in
``~/.chief``, or ``CHIEF_HOME``. Every ``chief`` process enters it first, so
instance paths stay relative; only code-owned files are anchored to the
checkout.
"""

import os
import shutil
import subprocess
from collections.abc import Mapping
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


def seed_instance(code: Path, home: Path) -> list[str]:
    """Lay out the instance and copy in core's skills, classifiers and agents.

    An existing file may be chief's own edit, so it is overwritten only when it
    is byte for byte an older version core shipped: nobody edited that, and it
    goes on describing what core no longer does.

    Args:
        code: The checkout holding the source copies.
        home: The instance directory.

    Returns:
        The instance-relative paths of the files copied.
    """
    for name, mode in (("data", 0o777), ("agents", 0o777), ("secrets", 0o700)):
        (home / name).mkdir(parents=True, exist_ok=True, mode=mode)
    seeded: list[str] = []
    for source_name, target_name in _SEEDS:
        source = code / source_name
        # File by file: a skill dir that lost its SKILL.md still needs seeding.
        for original in sorted(source.rglob("*")):
            relative = original.relative_to(source)
            # The top-level README documents the source side only.
            if not original.is_file() or relative == Path("README.md"):
                continue
            target = home / target_name / relative
            if target.exists() and (
                target.read_bytes() == original.read_bytes()
                # The second path is where these were tracked before the move.
                or not _shipped_before(
                    code,
                    target,
                    f"{source_name}/{relative.as_posix()}",
                    f"{target_name}/{relative.as_posix()}",
                )
            ):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            seeded.append(f"{target_name}/{relative.as_posix()}")
    return seeded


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
