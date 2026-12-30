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

from datetime import datetime
from pathlib import Path

from chief.private_file import write_private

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
