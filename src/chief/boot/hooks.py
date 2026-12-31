"""Boot-time assembly of the hook registry.

The cwd-relative discovery constants are imported here, so this module is what
tests patch to isolate a boot from the operator's install state (see
``tests/conftest.py``).
"""

from collections.abc import Callable
from pathlib import Path

from chief.audit import AuditLog
from chief.budget import Budget
from chief.classifier_files import instance_registry
from chief.classifier_models import ClassifierModels
from chief.classifiers import Classifier
from chief.config import Config, load_raw
from chief.home import chief_home, code_dir
from chief.hooks.context import NO_SESSIONS, NO_SQUADS, SessionFacts, SquadFacts
from chief.hooks.loader import load_hooks
from chief.hooks.posttool import FailClosed
from chief.hooks.registry import HookRegistry
from chief.install.updatecheck import STATUS_PATH, session_start_notice
from chief.pkg import CLONED_PACKAGES_DIR, PackageLibrary
from chief.pkg.sync import recover_clone
from chief.provider.base import Provider
from chief.registry_apply import INSTALLED_REGISTRY, load_installed
from chief.screen import (
    SCREEN_MAX_WAVES,
    SCREEN_WITHHELD,
    Screen,
    tool_screen_hook,
)
from chief.typesafe import TypeSafeClient

# The core tool screen's base budget, as a share of the hook runner's timeout.
# Its budget grows with the result's size, and the runner's bound on it sits
# above the largest one, so the screen's own timeout is what normally fires.
SCREEN_TIMEOUT_SHARE = 0.8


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
        data_root=Path("data/hooks"),
        classifier=classifier,
        squads=squads,
        sessions=sessions,
    )
    # Core registers under a package name like anyone else; accessors sort by it.
    # Git runs in the checkout; the cached verdict is instance data.
    notice = session_start_notice(
        code_dir(),
        source=config.update_source,
        status_path=chief_home() / STATUS_PATH,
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
