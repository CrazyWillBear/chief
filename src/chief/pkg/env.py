"""Per-package Python environments under the instance's ``packages/``.

A package with Python dependencies ships a ``pyproject.toml``; its
``install.sh`` builds the environment and its ``UNINSTALL.md`` removes it, so
core's ``pyproject.toml`` and ``uv.lock`` never change for a package::

    python -m chief.pkg.env sync <name> <package_dir>
    python -m chief.pkg.env remove <name>
"""

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from chief.home import enter_home
from chief.pkg.loader import is_safe_package_name

#: Relative to the instance dir, like every other instance path.
PACKAGE_ENVS_DIR = Path("packages")

#: Prints each argument that does not import; mirrors ``loader.dep_importable``.
_MISSING_PROBE = """
import importlib.util, sys
for dep in sys.argv[1:]:
    try:
        found = importlib.util.find_spec(dep) is not None
    except ModuleNotFoundError:
        found = False
    if not found:
        print(dep)
"""


def env_dir(name: str, root: Path = PACKAGE_ENVS_DIR) -> Path:
    """Locate one package's environment directory.

    Args:
        name: The package name.
        root: The directory holding the environments.

    Returns:
        ``root/name``.

    Raises:
        ValueError: If ``name`` is not a safe package name.
    """
    if not is_safe_package_name(name):
        raise ValueError(f"unsafe package name: {name!r}")
    return root / name


def sync_env(name: str, source: Path, root: Path = PACKAGE_ENVS_DIR) -> Path:
    """Build or refresh a package's environment from its ``pyproject.toml``.

    Args:
        name: The package name.
        source: The package directory; its ``uv.lock`` is used when it has one.
        root: The directory holding the environments.

    Returns:
        The environment directory.

    Raises:
        ValueError: If ``name`` is not a safe package name.
        FileNotFoundError: If the package has no ``pyproject.toml``.
        RuntimeError: If ``uv sync`` fails, carrying its stderr.
    """
    env = env_dir(name, root)
    pyproject = source / "pyproject.toml"
    if not pyproject.is_file():
        raise FileNotFoundError(f"no pyproject.toml in {source}")
    env.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pyproject, env / "pyproject.toml")
    if (source / "uv.lock").is_file():
        shutil.copyfile(source / "uv.lock", env / "uv.lock")
    # install.sh runs with UV_PROJECT naming core; nothing inherited may steer
    # this sync at another project or venv.
    environ = {
        key: value
        for key, value in os.environ.items()
        if key not in ("UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV")
    }
    result = subprocess.run(
        ["uv", "sync", "--project", str(env)],
        env=environ,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(result.stderr)
    return env


def remove_env(name: str, root: Path = PACKAGE_ENVS_DIR) -> bool:
    """Delete a package's environment.

    Args:
        name: The package name.
        root: The directory holding the environments.

    Returns:
        Whether there was one to delete.

    Raises:
        ValueError: If ``name`` is not a safe package name.
    """
    env = env_dir(name, root)
    if not env.exists():
        return False
    shutil.rmtree(env)
    return True


def env_missing(
    name: str, deps: Sequence[str], root: Path = PACKAGE_ENVS_DIR
) -> list[str] | None:
    """Find which import names a package's own environment cannot import.

    Args:
        name: The package name.
        deps: Import names to look for.
        root: The directory holding the environments.

    Returns:
        The missing names, or ``None`` when the package has no environment.

    Raises:
        subprocess.CalledProcessError: If the environment's Python fails.
    """
    if not is_safe_package_name(name):
        return None
    python = root / name / ".venv" / "bin" / "python"
    if not python.exists():
        return None
    result = subprocess.run(
        [str(python), "-c", _MISSING_PROBE, *deps],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.split()


def main(argv: list[str] | None = None) -> None:
    """Build or remove a package environment from the command line.

    Args:
        argv: Command-line arguments; ``sys.argv[1:]`` when None.

    Raises:
        SystemExit: On a usage error, an unsafe name, a missing
            ``pyproject.toml``, or a failed sync.
    """
    parser = argparse.ArgumentParser(prog="chief.pkg.env")
    sub = parser.add_subparsers(dest="command", required=True)
    sync = sub.add_parser("sync", help="build a package's environment")
    sync.add_argument("name")
    sync.add_argument("package_dir", type=Path)
    sub.add_parser("remove", help="delete a package's environment").add_argument("name")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "sync":
            env = sync_env(args.name, args.package_dir)
            print(f"synced {args.name} in {env}")
        elif remove_env(args.name):
            print(f"removed {env_dir(args.name)}")
        else:
            print(f"no environment for {args.name}")
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":  # pragma: no cover
    enter_home()
    main()
