"""What ``chief update`` and the ``update`` tool do: core, then the packages clone.

Apart from :mod:`.update`, which the entrypoint loads before anything else to revert a
broken release: whatever that imports must not break with it.
"""

from collections.abc import Callable
from pathlib import Path

from chief.config import Config
from chief.install import checkout
from chief.install.update import sync_deps, update
from chief.install.update_guard import marker_path, update_lock
from chief.pkg.update import update_packages


def update_box(
    *,
    repo_dir: Path,
    config: Config,
    say: Callable[[str], None] = print,
    sync: Callable[[Path], str | None] = sync_deps,
    on_switched: Callable[[str], None] | None = None,
    retry_reverted: bool = False,
    packages_only: bool = False,
) -> int:
    """Update core as :func:`~chief.install.update.update` does, then the packages clone.

    Args:
        repo_dir: The box's git checkout.
        config: Names both sources.
        say: Sink for progress and error lines.
        sync: As in :func:`~chief.install.update.update`.
        on_switched: As in :func:`~chief.install.update.update`.
        retry_reverted: As in :func:`~chief.install.update.update`.
        packages_only: Leave core alone.

    Returns:
        Core's exit code, whatever became of the packages; with ``packages_only``
        ``1`` when they could not be fetched.
    """
    code = 0
    if not packages_only:
        code = update(
            repo_dir=repo_dir,
            source=config.update_source,
            say=say,
            sync=sync,
            on_switched=on_switched,
            retry_reverted=retry_reverted,
        )
        if code != 0 and not _at_rest(repo_dir):
            say("packages: not fetched, since core is not settled on a release.")
            return code
    fetched = update_packages(config.packages_repo, config.packages_dir, say)
    return code if not packages_only else int(not fetched)


def _at_rest(repo_dir: Path) -> bool:
    """Tell whether no update is running, on trial, or waiting to be reverted."""
    try:
        marker = marker_path(repo_dir)
        with update_lock(marker, 0) as free:
            return free and not marker.exists()
    except checkout.GitError:
        return False
