"""Move the packages clone and say what each installed package needs after it.

Nothing of a package runs here, and nothing in the instance's own config or skills
changes: installed skills are copies, and the rest is for whoever reads the answer.
"""

import logging
from collections.abc import Callable
from pathlib import Path

from chief.pkg.loader import (
    CLONED_PACKAGES_DIR,
    Package,
    PackageLibrary,
    parse_manifest,
    sanitize_package_name,
)
from chief.pkg.sync import (
    FETCH_TIMEOUT_SECONDS,
    CloneError,
    ReadNew,
    Synced,
    sync_clone,
)
from chief.registry_apply import INSTALLED_REGISTRY, load_installed

logger = logging.getLogger(__name__)

_ENV_FILES = ("pyproject.toml", "uv.lock")
_STEP_FILES = ("INSTALL.md", "install.sh")


def update_packages(
    repo_url: str, bundled: Path, say: Callable[[str], None] = print
) -> bool:
    """Move the clone to the newest commit of the packages repo; never raises.

    Args:
        repo_url: ``packages_repo``; empty fetches nothing.
        bundled: The bundled packages, which win a name over the clone's.
        say: Sink for what happened.

    Returns:
        False when it failed; the answer says whether the clone moved.
    """
    if not repo_url:
        say("packages: none fetched, packages_repo is empty in config.yaml.")
        return True
    try:
        before = _installed(bundled)
        synced = refresh(repo_url, bundled)
        say(f"packages: {synced.summary}.")
        _report(before, _installed(bundled), synced.changed, say)
    except CloneError as exc:
        say(f"packages: {CLONED_PACKAGES_DIR} left as it is: {exc}")
        return False
    except Exception as exc:
        # Core may have switched just before, and its restart must still be asked for.
        logger.exception("updating the packages failed")
        say(f"packages: failed, chief's log has the details: {type(exc).__name__}")
        return False
    return True


def refresh(
    repo_url: str, bundled: Path, fetch_timeout: float = FETCH_TIMEOUT_SECONDS
) -> Synced:
    """Move the clone, unless that would break an installed package's manifest.

    Args:
        repo_url: ``packages_repo``.
        bundled: The bundled packages, which win a name over the clone's.
        fetch_timeout: Seconds a fetch may take.

    Returns:
        What moved.

    Raises:
        CloneError: Nothing moved, for the reason given.
    """

    def check(read: ReadNew) -> None:
        for name, package in _installed(bundled).items():
            path = f"{package.path.name}/manifest.yaml"
            text = read(path)
            if text is not None and parse_manifest(text, Path(path)) is None:
                raise CloneError(
                    f"the newest {path} is not valid, and {name} is installed; "
                    "it has to be fixed in the packages repo"
                )

    return sync_clone(repo_url, CLONED_PACKAGES_DIR, fetch_timeout, check)


def _report(
    before: dict[str, Package],
    after: dict[str, Package],
    changed: frozenset[str],
    say: Callable[[str], None],
) -> None:
    touched = []
    for name, package in sorted(before.items()):
        prefix = f"{package.path.name}/"
        files = {f.removeprefix(prefix) for f in changed if f.startswith(prefix)}
        if files:
            needs = _needs(package, after.get(name), files)
            touched.append(f"- {name}: {'; '.join(needs) or 'nothing more to do'}")
    if touched:
        say("installed packages that changed, and what each needs:")
        say("\n".join(touched))
    elif changed:
        say("no installed package changed.")


def _installed(bundled: Path) -> dict[str, Package]:
    """The installed packages that come from the clone, by name."""
    registry = load_installed(INSTALLED_REGISTRY)
    return {
        package.name: package
        for package in PackageLibrary((bundled, CLONED_PACKAGES_DIR)).scan()
        if package.name in registry and package.path.parent == CLONED_PACKAGES_DIR
    }


def _needs(old: Package, new: Package | None, files: set[str]) -> list[str]:
    unhooked = ["its hooks stop loading at the next start"] if old.hooks else []
    if new is None:
        return ["it is no longer in the packages repo by that name", *unhooked]
    needs = [] if new.hooks else unhooked
    needs += [
        f"copy its skill {sanitize_package_name(Path(skill).name)} to skills/ again"
        for skill in new.skills
        if any(file.startswith(f"{skill}/") for file in files)
    ]
    if (old.config_keys, old.mcp_servers) != (new.config_keys, new.mcp_servers):
        needs.append("compare its config.yaml entries with its manifest.yaml")
    if files.intersection(_STEP_FILES):
        needs.append("read what changed in its INSTALL.md and install.sh")
    if files.intersection(_ENV_FILES):
        needs.append("the owner rebuilds its Python environment")
    if (new.hooks or new.mcp_servers) and any(not f.endswith(".md") for f in files):
        needs.append("restart: its hooks or server load then")
    return needs
