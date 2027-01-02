"""``chief-pkg``: the package-discovery CLI the agent runs via Bash.

Discovery only — ``search <query>`` and ``list``, each with ``--installed``.
Output names each package with its description, source (bundled vs cloned),
installed status, and on-disk path, so the agent reads and edits it in place.
The CLI owns a local clone of the chief-packages repo and reads across two
roots — bundled ``packages/`` and the clone — bundled winning name collisions.
Install/uninstall are document-driven; there is no ``remove`` here (PRD #198).

Outside the sandbox every invocation refreshes the clone first, and ``update`` does
only that and reports what moved. The sandboxed shell can do neither (no network, and
the clone is read-only there): the daemon's ``update`` tool does it. The refresh is
bounded and fails soft: a stale clone beats a wedged CLI.
"""

import argparse
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from chief.config import Config, load_config, load_raw
from chief.home import code_dir, enter_home
from chief.pkg import (
    CLONED_PACKAGES_DIR,
    Package,
    PackageLibrary,
    config_value,
    dep_importable,
    hook_problems,
)
from chief.pkg.env import PACKAGE_ENVS_DIR, env_missing
from chief.pkg.sync import PULL_TIMEOUT_SECONDS, CloneError
from chief.pkg.update import refresh, update_packages
from chief.registry_apply import INSTALLED_REGISTRY, load_installed
from chief.tools.shell.sandbox import PACKAGES_DIR_ENV, SANDBOXED_ENV


@dataclass(frozen=True)
class Row:
    """One discovered package as the CLI reports it.

    Attributes:
        source: ``"bundled"`` or ``"cloned"``.
        installed: Whether the package is in the installed registry.
        path: Where the package lives on disk.
    """

    name: str
    description: str
    source: str
    installed: bool
    path: Path


def discover(
    bundled_root: Path, clone_root: Path, installed: Mapping[str, object]
) -> list[Row]:
    """Scan both package roots into rows tagged with installed status.

    Args:
        bundled_root: The bundled ``packages/`` directory; wins name collisions.
        clone_root: The local clone of the chief-packages repo.
        installed: The installed registry, keyed by package name.

    Returns:
        The rows, sorted by name.
    """
    library = PackageLibrary((bundled_root, clone_root))
    rows = []
    for package in library.scan():
        source = "bundled" if _under(package, bundled_root) else "cloned"
        rows.append(
            Row(
                name=package.name,
                description=package.description,
                source=source,
                installed=package.name in installed,
                path=package.path,
            )
        )
    return sorted(rows, key=lambda r: r.name)


def _under(package: Package, root: Path) -> bool:
    try:
        package.path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


_ABSENT = object()


def _config_has(config_raw: Mapping[str, object], key: str) -> bool:
    """Check whether a dotted manifest key is present in the raw config."""
    # A sentinel, not None: a key present with a null value still counts.
    return config_value(config_raw, key, _ABSENT) is not _ABSENT


def verify_install(
    package: Package,
    installed: Mapping[str, object],
    config_raw: Mapping[str, object] | None,
    skills_root: Path = Path("skills"),
    secrets_root: Path = Path("secrets"),
    envs_root: Path = PACKAGE_ENVS_DIR,
) -> list[str]:
    """Check that everything a package declares actually landed.

    Args:
        package: The package to check.
        installed: The installed registry, keyed by package name.
        config_raw: The raw, nested ``config.yaml`` contents; None where it can't
            be read.
        skills_root: Directory installed skills land in.
        secrets_root: Directory secret files land in.
        envs_root: Directory holding the per-package Python environments.

    Returns:
        One message per missing piece; empty means fully installed.
    """
    # A half-install (skills copied but no registry entry, a config key missing)
    # must be reported: the hooks loader skips such a package and discovery
    # lists it uninstalled, with nothing saying why.
    problems = []
    if package.hooks:
        problems.extend(hook_problems(package.path, package.hooks))
    if package.name not in installed:
        problems.append(
            "not registered in data/installed.yaml — run: uv run --project "
            f"{code_dir()} python -m chief.registry_apply {package.name} "
            "(sandboxed shell: see the package-manager skill)"
        )
    for skill in package.skills:
        # Manifests list package-relative paths (skills/<name>); the install
        # lands at skills_root/<name> — compare on the basename.
        name = Path(skill).name
        if not (skills_root / name / "SKILL.md").exists():
            problems.append(f"skill '{name}' missing at {skills_root / name}")
    if config_raw is None:
        if package.mcp_servers or package.config_keys:
            problems.append(
                "config.yaml: can't be checked from this chat's shell — ask the "
                "owner to verify it in their own chat"
            )
    else:
        for key in package.config_keys:
            if not _config_has(config_raw, key):
                problems.append(f"config key '{key}' absent from config.yaml")
    for secret in package.secrets:
        if (secrets_root / secret).exists():
            continue
        if os.environ.get(SANDBOXED_ENV):  # the sandbox hides secrets/ entirely
            problems.append(
                f"secrets/{secret}: can't be checked from the sandboxed shell "
                "— ask the owner to confirm it exists"
            )
        else:
            problems.append(f"secret file '{secret}' absent from {secrets_root}/")
    missing = env_missing(package.name, package.python_deps, envs_root)
    if missing is None:  # no environment of its own: core's must have them
        missing = [d for d in package.python_deps if not dep_importable(d)]
    for dep in missing:
        problems.append(
            f"python dependency '{dep}' not importable (python_deps lists "
            "import names) — create the package's environment: uv run --project "
            f"{code_dir()} python -m chief.pkg.env sync {package.name} "
            f"{package.path}"
        )
    if config_raw is not None:
        for server in package.mcp_servers:  # same dotted lookup as config_keys
            if not _config_has(config_raw, f"mcp_servers.{server.name}"):
                problems.append(f"mcp server '{server.name}' absent from config.yaml")
    return problems


def _matches(row: Row, query: str) -> bool:
    needle = query.lower()
    return needle in row.name.lower() or needle in row.description.lower()


def render(rows: list[Row]) -> str:
    """Format rows for the terminal, two lines per package.

    Args:
        rows: The packages to show.

    Returns:
        The text, or ``"no packages found"`` when there are none.
    """
    if not rows:
        return "no packages found"
    lines = []
    for row in rows:
        status = "installed" if row.installed else "available"
        lines.append(f"{row.name}  [{status}] ({row.source})  {row.path}")
        lines.append(f"    {row.description}")
    return "\n".join(lines)


def _run(argv: list[str], rows: list[Row]) -> str:
    parser = argparse.ArgumentParser(prog="chief-pkg")
    sub = parser.add_subparsers(dest="command", required=True)
    search = sub.add_parser("search", help="find packages by name/description")
    search.add_argument("query")
    search.add_argument("--installed", action="store_true")
    listing = sub.add_parser("list", help="list all packages")
    listing.add_argument("--installed", action="store_true")
    # Handled in main() before we get here; declared so it shows up in --help.
    sub.add_parser("update", help="pull the packages clone and report")
    sub.add_parser("verify", help="check a package is fully installed")
    args = parser.parse_args(argv)
    if args.installed:
        rows = [r for r in rows if r.installed]
    if args.command == "search":
        rows = [r for r in rows if _matches(r, args.query)]
    return render(rows)


def _run_verify(name: str, config: Config, *, hidden: bool = False) -> None:
    library = PackageLibrary((config.packages_dir, CLONED_PACKAGES_DIR))
    package = library.get(name)
    if package is None:
        raise SystemExit(f"no such package: {name}")
    raw = None if hidden else load_raw()
    problems = verify_install(package, load_installed(INSTALLED_REGISTRY), raw)
    if problems:
        print(f"{name}: install INCOMPLETE")
        for problem in problems:
            print(f"  - {problem}")
        raise SystemExit(1)
    print(f"verified: {name} is fully installed")


def main(argv: list[str] | None = None) -> None:
    """Run the ``chief-pkg`` CLI, refreshing the packages clone first.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv``.

    Raises:
        SystemExit: On a usage error, an unknown package, an incomplete install
            found by ``verify``, or an ``update`` that moved nothing because it failed.
    """
    args = sys.argv[1:] if argv is None else argv
    enter_home()
    # Set where config.yaml is hidden from this shell, with all that is needed of it.
    packages = os.environ.get(PACKAGES_DIR_ENV)
    config = Config(packages_dir=Path(packages)) if packages else load_config()
    sandboxed = bool(os.environ.get(SANDBOXED_ENV))
    if args[:1] == ["update"]:
        if sandboxed:
            raise SystemExit(
                "the sandboxed shell can't fetch packages: call the `update` tool "
                "with packages_only"
            )
        if not update_packages(config.packages_repo, config.packages_dir):
            raise SystemExit(1)
        return
    if config.packages_repo and not sandboxed:
        # The agent reads packages straight off disk, so a stale clone silently
        # serves yesterday's: refresh it, and say so when that fails.
        try:
            refresh(config.packages_repo, config.packages_dir, PULL_TIMEOUT_SECONDS)
        except (CloneError, OSError) as exc:
            print(f"warning: packages may be out of date: {exc}", file=sys.stderr)
    if args[:1] == ["verify"]:
        if len(args) != 2:
            raise SystemExit("usage: chief-pkg verify <name>")
        _run_verify(args[1], config, hidden=bool(packages))
        return
    rows = discover(
        config.packages_dir, CLONED_PACKAGES_DIR, load_installed(INSTALLED_REGISTRY)
    )
    print(_run(args, rows))
