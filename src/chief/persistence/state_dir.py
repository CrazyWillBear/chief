"""The folder holding the database and in-flight record, hidden from the shell.

``db_path`` still names the data dir (its parent) and the database's file name;
the file itself lives one folder down, so the wall can cover the journals sqlite
makes beside it without closing the rest of the data dir.
"""

import logging
import os
import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

logger = logging.getLogger(__name__)

_STATE_DIR = "state"
#: What sqlite keeps beside a database.
_SIDECARS = ("-journal", "-wal", "-shm")


def state_dir(db_path: Path) -> Path:
    """The walled folder for a configured ``db_path``.

    Args:
        db_path: ``config.db_path``.

    Returns:
        The folder; it may not exist yet.
    """
    return db_path.parent / _STATE_DIR


def package_state_root(db_path: Path) -> Path:
    """The private folder holding each package's own, one per package name.

    Args:
        db_path: ``config.db_path``.

    Returns:
        The folder; it may not exist yet.
    """
    return state_dir(db_path) / "hooks"


def database_file(db_path: Path) -> Path:
    """Where the database for a configured ``db_path`` really is.

    Args:
        db_path: ``config.db_path``.

    Returns:
        The file in :func:`state_dir`; it may not exist yet.
    """
    return state_dir(db_path) / db_path.name


def upgrade_copy(database: Path) -> Path:
    """Where the database is saved before upgrade steps change it.

    Args:
        database: The database file.

    Returns:
        The file beside it, so walled like it; it may not exist.
    """
    return database.with_name(f"{database.name}.before-upgrade")


def enter_state_dir(db_path: Path, records: Sequence[str] = ()) -> Path:
    """Make the state dir, bringing in what an older release kept beside it.

    Safe to repeat after a crash at any point. Run it with no other daemon on
    the instance and before the database is opened.

    Args:
        db_path: ``config.db_path``, where an older release kept the database.
        records: Names of other files that moved from the data dir with it.

    Returns:
        The database file to open; it does not exist on a fresh install.

    Raises:
        RuntimeError: The state dir is a symlink.
        OSError: The state dir or a copy could not be made.
        sqlite3.Error: The old database could not be read.
    """
    folder, new = state_dir(db_path), database_file(db_path)
    if folder.is_symlink():
        raise RuntimeError(f"{folder} is a symlink; remove it and start again")
    folder.mkdir(parents=True, exist_ok=True)
    moved = [db_path, *(db_path.parent / name for name in records)]
    # Only while there is no database here: the shell can write the old paths,
    # so what turns up there later may be planted.
    if not new.exists() and os.path.lexists(db_path) and not _leads_to(db_path, new):
        for old in moved[1:]:
            if old.is_file():
                shutil.copy(old, folder)
        # Last: the database appearing here is what marks the move as done.
        copy_database(db_path, new)
        for old in moved:
            if os.path.lexists(old):
                _link(old)
        logger.info("moved %s into %s", db_path, folder)
    for old in moved:
        if not os.path.lexists(old):
            _link(old)
        elif not _leads_to(old, folder / old.name):
            logger.warning("%s is not used; chief keeps it in %s", old, folder)
    return new


def adopt_old_records(db_path: Path, records: Sequence[str]) -> None:
    """Take in the records an older release saved after a revert.

    That release renames its file over the link, so its copy is newer than the
    one here. Call it only when such a release is known to have run: at any
    other time a file at the old path may be the shell's. Never raises.

    Args:
        db_path: ``config.db_path``.
        records: Names of the files, as given to :func:`enter_state_dir`.
    """
    if not database_file(db_path).exists():
        return  # never moved: enter_state_dir brings everything in
    for name in records:
        old, new = db_path.parent / name, state_dir(db_path) / name
        if old.is_symlink() or not old.is_file():
            continue
        try:
            copy_whole(old, new)
        except OSError:
            logger.exception("could not take in %s", old)
            continue
        _link(old)
        logger.info("took in %s, saved by an older release", old)


def copy_database(old: Path, new: Path, mode: int | None = None) -> None:
    """Copy a database so that ``new`` is whole: the old one or this one.

    Whatever journal or WAL is beside ``new`` goes with the database replaced.

    Args:
        old: The database to copy.
        new: What to make or replace.
        mode: The permission bits of ``new``; ``old``'s when None.

    Raises:
        OSError: The copy could not be written.
        sqlite3.Error: ``old`` could not be read.
    """
    partial = new.with_name(f"{new.name}-new")
    _remove(partial, ("", *_SIDECARS))  # a process that died making one
    try:
        partial.touch(mode=0o600)  # never readable by others while it fills
        # sqlite's own copy also takes in what a crash left in a journal or WAL.
        # mode=rw: a missing file must fail here, not come up as an empty database.
        source_uri = f"{Path(os.path.abspath(old)).as_uri()}?mode=rw"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(partial)) as target,
        ):
            source.backup(target)
        if mode is None:
            shutil.copymode(old, partial)
        else:
            partial.chmod(mode)
        # First: sqlite would replay a journal of the replaced file onto the new one.
        _remove(new, _SIDECARS)
        os.replace(partial, new)
    finally:
        # A failed copy must not go on filling the disk.
        _remove(partial, ("", *_SIDECARS))
    # On disk before the caller changes or removes the old one.
    descriptor = os.open(new.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove(database: Path, suffixes: Sequence[str]) -> None:
    for suffix in suffixes:
        Path(f"{database}{suffix}").unlink(missing_ok=True)


def copy_whole(old: Path, new: Path) -> None:
    """Copy ``old`` over ``new``, never leaving it half there.

    Args:
        old: A regular file.
        new: What to replace; it takes ``old``'s modification time.

    Raises:
        OSError: The copy failed.
    """
    partial = new.with_name(f"{new.name}-new")
    shutil.copyfile(old, partial)
    written = old.stat().st_mtime_ns
    os.utime(partial, ns=(written, written))
    os.replace(partial, new)


def _leads_to(link: Path, target: Path) -> bool:
    return os.path.realpath(link) == os.path.realpath(target)


def _link(old: Path) -> None:
    """Point the old path at the new file, replacing what is there."""
    # An update that fails its health check reverts to a release that opens the
    # old path; without the link it would start an empty database.
    partial = old.with_name(f"{old.name}-link")
    try:
        partial.unlink(missing_ok=True)
        partial.symlink_to(Path(_STATE_DIR, old.name))
        os.replace(partial, old)
    except OSError:
        # The shell can block this name, and must not stop boot by doing so.
        logger.warning("could not link %s to the state dir", old, exc_info=True)
