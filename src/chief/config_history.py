"""Timestamped copies of every ``config.yaml`` that booted healthy.

``config.yaml`` is gitignored — it holds ``owner_handles`` — so git offers no
undo for a bad write to it. These copies are that undo, restored by hand and
kept deliberately dumber than git: plain files in a directory, so ``ls`` is the
history, ``diff`` is the diff, and ``cp`` is the restore. Nothing restores them
automatically.

Written where the boot healthcheck passes, so the directory holds only configs
that actually came all the way up — a config too broken to boot never enters
the history it would have to be recovered from. A snapshot is skipped when the
content matches the newest one already there, which makes the directory a
record of every *change* rather than of every restart.
"""

import os
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

#: Snapshots kept before the oldest are trimmed. Config moves rarely (this
#: only writes on a *change*), so this is many changes deep, not many days.
KEEP = 20

#: Colons are not portable in filenames; dashes keep the stamp sortable, which
#: is what makes plain name order the same as write order.
STAMP_FORMAT = "%Y-%m-%dT%H-%M-%SZ"

#: The history's directory name under the data dir.
HISTORY_DIR = "config-history"


def snapshots(history_dir: Path) -> list[Path]:
    """List the snapshots in a history directory.

    Args:
        history_dir: The history directory; may not exist.

    Returns:
        Every file named by :data:`STAMP_FORMAT`, oldest first. Anything else
        in the directory (a hand-copied ``known-good.yaml``) is not a snapshot.
    """
    if not history_dir.is_dir():
        return []
    return sorted(path for path in history_dir.glob("*.yaml") if _is_stamped(path))


def snapshot(config_path: Path, history_dir: Path, now: datetime) -> Path | None:
    """Copy a config into the history, unless it is already the newest.

    Args:
        config_path: The config file to copy.
        history_dir: Where snapshots are kept; created if absent.
        now: The timestamp for the new snapshot's name.

    Returns:
        The file written, or None when there was no config to copy or it had
        not changed.
    """
    if not config_path.is_file():
        return None
    # Bytes, not text: a hand-edited config with a stray non-UTF-8 byte must not
    # raise on the boot path (#220). Writing the bytes already read, rather
    # than copying the file, keeps the snapshot exactly what was compared and
    # avoids ``copyfile``'s mode handling, which would widen a ``chmod 600``.
    return record_snapshot(
        config_path.read_bytes(),
        config_path.stat().st_mode & 0o777,
        history_dir,
        now,
    )


def record_snapshot(
    config: bytes, mode: int, history_dir: Path, now: datetime
) -> Path | None:
    """Record config bytes in the history, unless they are already the newest.

    Args:
        config: The config's bytes.
        mode: The permission bits for the snapshot.
        history_dir: Where snapshots are kept; created if absent.
        now: The timestamp for the new snapshot's name.

    Returns:
        The file written, or None when the newest snapshot already holds it.
    """
    kept = snapshots(history_dir)
    if kept and kept[-1].read_bytes() == config:
        return None
    history_dir.mkdir(parents=True, exist_ok=True)
    # ponytail: same-second boots collide on the name and the later wins.
    # Two *distinct* configs booting inside one second is not a real case;
    # add a counter suffix if it ever becomes one.
    written = history_dir / f"{now.strftime(STAMP_FORMAT)}.yaml"
    write_private(written, config, mode)
    # Skip the file just written: a box that boots with its clock set ahead
    # leaves a future-stamped entry sorting last forever, and once KEEP of
    # them exist this loop would otherwise unlink the live snapshot.
    for stale in snapshots(history_dir)[:-KEEP]:
        if stale != written:
            stale.unlink()
    return written


def _is_stamped(path: Path) -> bool:
    try:
        datetime.strptime(path.stem, STAMP_FORMAT)
    except ValueError:
        return False
    return True


def write_private(
    path: Path,
    data: bytes,
    mode: int,
    scratch_dir: Path | None = None,
    check: Callable[[Path], object] | None = None,
    *,
    in_place: bool = False,
    follow_link: bool = True,
) -> None:
    """Write ``data`` to ``path`` at ``mode`` by an fsynced temp file and rename.

    The file is never readable wider than ``mode``, and an interrupted write
    leaves the old ``path`` whole. ``in_place`` gives up the second promise: an
    existing file is rewritten rather than replaced, so a crash during that one
    small write can leave it short.

    Args:
        path: The file to replace. A symlink is followed: its target is
            replaced and the link kept, unless ``follow_link`` is False, when
            the link itself is replaced.
        data: Its new contents.
        mode: Its permission bits.
        scratch_dir: Where the temp file goes; default beside the file
            ``path`` resolves to. It must be on that file's filesystem.
        check: Runs on the temp file before ``path`` is touched; when it
            raises, ``path`` is left as it was.
        in_place: Keep the existing file's inode.
        follow_link: Whether a symlink at ``path`` is written through.

    Raises:
        OSError: The write or the rename failed.
        Exception: Whatever ``check`` raised. Either way the temp file is gone.
    """
    # Renaming onto a link replaces the link, so resolve to write through it.
    path = path.resolve() if follow_link else path.parent.resolve() / path.name
    # mkstemp creates it 0600 — not chmod'd after the write, as these files
    # hold ``owner_handles`` — under a name no other writer holds, so a second
    # write landing meanwhile cannot delete or overwrite it.
    scratch = scratch_dir if scratch_dir is not None else path.parent
    scratch.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=scratch, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if check is not None:
            check(tmp)
        # The shell sandbox's read-only bind sits on the file itself: renaming
        # over it detaches the bind and leaves the new file writable.
        if in_place and path.exists():
            _rewrite(path, data, mode)
            tmp.unlink()
        else:
            tmp.chmod(mode)
            os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _rewrite(path: Path, data: bytes, mode: int) -> None:
    """Overwrite an existing file's bytes, keeping its inode."""
    # Narrowed before the write, so the new bytes are never readable wider.
    path.chmod(mode)
    with path.open("r+b") as handle:
        handle.truncate(0)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
