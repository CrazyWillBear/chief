"""Move the packages clone and say what each installed package needs after it.

Nothing of a package runs here, and nothing in the instance's own config or skills
changes: installed skills are copies, and the rest is for whoever reads the answer.
"""

from collections.abc import Callable
from pathlib import Path

from chief.pkg.loader import (
    CLONED_PACKAGES_DIR,
    Package,
    PackageLibrary,
    sanitize_package_name,
)
from chief.pkg.sync import CloneError, sync_clone
from chief.registry_apply import INSTALLED_REGISTRY, load_installed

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
        False when the clone could not be moved, and so is as it was.
    """
    if not repo_url:
        say("packages: none fetched, packages_repo is empty in config.yaml.")
        return True
    before = _installed(bundled)
    try:
        synced = sync_clone(repo_url, CLONED_PACKAGES_DIR)
    except (CloneError, OSError) as exc:
        say(f"packages: {CLONED_PACKAGES_DIR} left as it is: {exc}")
        return False
    say(f"packages: {synced.summary}.")
    after = _installed(bundled)
    touched = []
    for name, package in sorted(before.items()):
        prefix = f"{package.path.name}/"
        files = {f.removeprefix(prefix) for f in synced.changed if f.startswith(prefix)}
        if files:
            needs = _needs(package, after.get(name), files)
            touched.append(f"- {name}: {'; '.join(needs) or 'nothing more to do'}")
    if touched:
        say("installed packages that changed, and what each needs:")
        say("\n".join(touched))
    elif synced.changed:
        say("no installed package changed.")
    return True


def _installed(bundled: Path) -> dict[str, Package]:
    """The installed packages that come from the clone, by name."""
    registry = load_installed(INSTALLED_REGISTRY)
    return {
        package.name: package
        for package in PackageLibrary((bundled, CLONED_PACKAGES_DIR)).scan()
        if package.name in registry and package.path.parent == CLONED_PACKAGES_DIR
    }


def _needs(old: Package, new: Package | None, files: set[str]) -> list[str]:
    if new is None:
        return ["it is no longer in the packages repo, so its hooks stop loading"]
    needs = [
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
