"""Boot-time assembly of the hook registry.

The cwd-relative discovery constants are imported here, so this module is what
tests patch to isolate a boot from the operator's install state (see
``tests/conftest.py``).
"""

import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from chief.audit import AuditLog
from chief.budget import Budget
from chief.classifier_files import instance_registry
from chief.classifier_models import ClassifierModels
from chief.classifiers import Classifier
from chief.config import Config, ConfigError, load_raw, yaml_position
from chief.home import chief_home, code_dir
from chief.hooks.context import NO_SESSIONS, NO_SQUADS, SessionFacts, SquadFacts
from chief.hooks.loader import load_hooks
from chief.hooks.posttool import FailClosed
from chief.hooks.registry import HookRegistry
from chief.install.updatecheck import session_start_notice
from chief.persistence.private_files import UPDATE_STATUS
from chief.persistence.state_dir import package_state_root, state_dir
from chief.pkg import (
    CLONED_PACKAGES_DIR,
    Package,
    PackageLibrary,
    config_value,
    is_safe_package_name,
)
from chief.pkg.sync import recover_clone
from chief.provider.base import Provider
from chief.registry_apply import INSTALLED_REGISTRY, load_installed
from chief.screen import (
    SCREEN_MAX_WAVES,
    SCREEN_WITHHELD,
    Screen,
    tool_screen_hook,
)
from chief.tools.nofollow import real_path
from chief.typesafe import TypeSafeClient

logger = logging.getLogger(__name__)

# The core tool screen's base budget, as a share of the hook runner's timeout.
# Its budget grows with the result's size, and the runner's bound on it sits
# above the largest one, so the screen's own timeout is what normally fires.
SCREEN_TIMEOUT_SHARE = 0.8
# Each package's hook data lives in ``<_DATA_ROOT>/<name>``, relative to the instance.
_DATA_ROOT = Path("data/hooks")


def build_typesafe(config: Config, budget: Budget) -> TypeSafeClient | None:
    """Build the client that answers as ``jev``.

    Args:
        config: Supplies the typesafe settings and the key.
        budget: Where request cost is recorded.

    Returns:
        The client, or None without a key.
    """
    if not config.typesafe_api_key:
        return None
    # A stalled TypeSafe must fail inside the tool screen's budget, leaving
    # the fallback time to run, rather than eat the whole budget itself.
    base_s = config.hooks_timeout_seconds * SCREEN_TIMEOUT_SHARE
    return TypeSafeClient(
        config.typesafe_api_key,
        budget=budget,
        base_url=config.typesafe_base_url,
        model=config.typesafe_model,
        usd_per_mtok=config.typesafe_usd_per_mtok,
        timeout_s=min(config.typesafe_timeout_s, base_s / 2),
    )


def build_hooks(
    config: Config,
    provider: Provider,
    budget: Budget,
    audit: AuditLog | None = None,
    *,
    default_model: Callable[[], str],
    own_model: Callable[[str | None], str | None] = lambda model: model,
    squads: SquadFacts = NO_SQUADS,
    sessions: SessionFacts = NO_SESSIONS,
    screened: list[str] | None = None,
) -> tuple[HookRegistry, Classifier, Screen]:
    """Build the hook registry, the classifier, and the tool screen.

    The classifier is built first and returned because hooks *and* monitors
    share it; the screen rides on it and is registered as the core ``post_tool``
    hook. Where config names no backup model, both follow ``default_model`` on
    each call.

    Args:
        config: Daemon config supplying models, timeouts and screen settings.
        provider: Model provider the classifier calls.
        budget: Spend tracker shared with TypeSafe and the classifier.
        audit: Log the classifier and the screen record their runs to, if any.
        default_model: Reads the live default model on each call.
        own_model: Returns a configured model that can run, else None.
        squads: What package hooks may read about squads.
        sessions: What package hooks may read and write about each chat's own
            settings.
        screened: The tool globs the injection screen reads live; config's if None.

    Returns:
        The registry with every installed package's hooks, the shared
        classifier, and the screen.
    """
    hooks = HookRegistry()
    base_s = config.hooks_timeout_seconds * SCREEN_TIMEOUT_SHARE
    classifier = Classifier(
        provider,
        instance_registry(
            config.classifiers_dir,
            config.packages_dir,
            cloned=CLONED_PACKAGES_DIR,
            installed=INSTALLED_REGISTRY,
        ),
        default_model,
        typesafe=build_typesafe(config, budget),
        models=ClassifierModels(config.models, config.classifiers),
        audit=audit,
        own_model=own_model,
        # As for TypeSafe: a stalled first model leaves the backup its half.
        timeout_s=base_s / 2,
    )
    screen = Screen(
        classifier,
        threshold=config.typesafe_screen_threshold,
        audit=audit,
    )
    whole = recover_clone(CLONED_PACKAGES_DIR)  # before anything in it is loaded
    cloned = (CLONED_PACKAGES_DIR,) if whole else ()
    load_hooks(
        library=PackageLibrary((config.packages_dir, *cloned)),
        installed=load_installed(INSTALLED_REGISTRY),
        registry=hooks,
        provider=provider,
        models=config.models,
        budget=budget,
        raw_config=load_raw(),
        disabled=config.hooks_disabled,
        data_root=_DATA_ROOT,
        private_root=package_state_root(config.db_path),
        classifier=classifier,
        squads=squads,
        sessions=sessions,
    )
    # Core registers under a package name like anyone else; accessors sort by it.
    # Git runs in the checkout; the cached verdict is instance data.
    notice = session_start_notice(
        code_dir(),
        source=config.update_source,
        status_path=chief_home() / state_dir(config.db_path) / UPDATE_STATUS,
    )
    hooks.register_session_start("core", notice)
    hooks.register_post_tool(
        "core",
        tool_screen_hook(
            screen,
            base_s,
            config.typesafe_screen_tools if screened is None else screened,
        ),
    )
    hooks.set_post_tool_fail_closed(
        FailClosed(
            "core",
            base_s * SCREEN_MAX_WAVES / SCREEN_TIMEOUT_SHARE,
            SCREEN_WITHHELD,
            lambda call: screen.outage.withheld(call.name, "runner"),
        )
    )
    return hooks, classifier, screen


def package_private_folders(config: Config, root: Path) -> tuple[Path, ...]:
    """List the package folders a chat with other people must not reach.

    For each package found that declares ``private_folder_keys``, installed or not:
    the folders its config names, and its own hook data dir, which holds what it
    derives from them (an index, say, that holds their text). Disabling its hooks
    does not unhide them. For each that may run an MCP server: its data dirs, made
    if missing.

    Args:
        config: Supplies the packages dir.
        root: The instance dir.

    Returns:
        The folders to hide as they are now, each existing, or all that a config
        names on a Mac, which hides by name.
    """
    # Scanned whether or not the clone is whole: only config keys are read here, and
    # a clone left half-moved can only add folders to hide, never remove them.
    recover_clone(CLONED_PACKAGES_DIR)
    library = PackageLibrary((config.packages_dir, CLONED_PACKAGES_DIR))
    raw = _load_raw_unquoted()
    packages = library.scan()
    found = _server_data(root, packages)
    # Not the install registry: a broken one, or an uninstall that leaves the config
    # behind, must not unhide anything.
    for package in packages:
        if not package.private_folder_keys or not is_safe_package_name(package.name):
            continue
        named = [(key, config_value(raw, key)) for key in package.private_folder_keys]
        kept = (root / _DATA_ROOT / package.name).is_dir()
        if kept or any(value for _, value in named):
            data = _made_to_hide(root / _DATA_ROOT / package.name)
            if data is not None:
                found.append(data)
        for key, value in named:
            found += _private_folders(root, key, value)
    return tuple(found)


def serverless_packages(packages: Sequence[Package]) -> set[str]:
    """Name the packages known to run no MCP server.

    Args:
        packages: Those whose manifests could be read; one that couldn't may run one.

    Returns:
        Their names.
    """
    return {package.name for package in packages if not package.mcp_servers}


def _server_data(root: Path, packages: Sequence[Package]) -> list[Path]:
    """The data dirs of the packages that may run a server: a browser's logins, say."""
    # Found or installed: an uninstall may keep the data.
    names = {*map(str, load_installed(root / INSTALLED_REGISTRY))}
    names |= {package.name for package in packages}
    # Made now, so a shell can't put a link in their place first.
    folders = (
        _made_to_hide(root / base / name)
        for name in sorted(names - serverless_packages(packages))
        if is_safe_package_name(name)
        for base in (Path("data"), _DATA_ROOT)
    )
    return [folder for folder in folders if folder is not None]


def _load_raw_unquoted() -> dict[str, Any]:
    """Read config.yaml for a tool call; a failure's detail goes to the log alone."""
    try:
        return load_raw()
    # PyYAML raises nearly anything on a bad value.
    except Exception as exc:
        # The chat calling may have other people in it, and the error's text can
        # quote a line of the file, a secret on it included. Only ConfigError is
        # chief's own wording, safe for the log.
        if isinstance(exc, ConfigError):
            why = str(exc)
        else:
            why = f"{type(exc).__name__}{yaml_position(exc)}"
        logger.warning("config.yaml can't be read: %s", why)
        raise ConfigError("chief's config can't be read right now") from None


def _made_to_hide(folder: Path) -> Path | None:
    """Make a folder, or what a link there leads to, so it can be hidden.

    None if it cannot be made.
    """
    try:
        real_path(folder).mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning("cannot hide %s from the shell", folder, exc_info=True)
        return None
    return folder


def _private_folders(root: Path, key: str, value: object) -> list[Path]:
    """The existing folders a config value names; anything but names is logged."""
    if value is None:
        return []
    names = value if isinstance(value, list) else [value]
    folders: list[Path] = []
    for name in names:
        if not isinstance(name, str):
            logger.warning("%s holds %r, not a folder name; hiding nothing", key, name)
            continue
        if not name.strip():  # a blank name would be the root itself
            continue
        try:
            folder = root / Path(name).expanduser()
        except RuntimeError:  # an unknown ~user; the package reads it literally
            logger.warning("%s holds %r, which has no home; hiding nothing", key, name)
            continue
        try:
            there: bool | None = folder.exists()
        except OSError:  # a parent this account cannot read, or a dead sync mount
            logger.warning(
                "cannot check %s, so it is hidden only on a Mac", folder, exc_info=True
            )
            there = None
        if there or sys.platform == "darwin":
            folders.append(folder)
        elif there is False:
            logger.warning("%s names %s, not there yet: not hidden", key, folder)
    return folders
