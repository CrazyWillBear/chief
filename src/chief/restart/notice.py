"""The restart notice: who asked for a restart, so the reboot reports back.

A restart replaces the process mid-conversation, and the owner had no way to
tell when chief was serving again short of poking the thread. The controller
writes the requesting thread here in the breath before ``os.execv``; the fresh
daemon consumes the file once its adapters are up and sends the outcome there
live, then records it in the thread once that thread's boot resume is done
(``entrypoint.report_restart``).

Two rules keep the report honest, because a notice on disk is claimed by
whatever boots next — not necessarily the restart that wrote it:

* written as late as possible (at the exec, not when the restart is requested
  — those are a whole turn plus the drain apart), so the window in which an
  unrelated crash or ``launchctl kickstart`` could claim it is microseconds;
* stamped, and dropped unread past :data:`NOTICE_TTL_SECONDS` or when stamped in
  the future — a notice whose exec never happened expires instead of
  congratulating a later reboot.

Kept in chief's private folder and consumed on read, so a later crash-restart
can't resurrect a stale "restart success".
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from chief.persistence.private_files import RESTART_NOTICE

logger = logging.getLogger(__name__)

# A restart's own reboot lands in seconds.
# Anything older means the exec never happened and something else is booting.
NOTICE_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class RestartNotice:
    """Who asked for the restart, and why.

    Attributes:
        channel: The channel the restart was asked on.
        thread_key: The thread it was asked in.
        reason: Why the restart was asked for.
    """

    channel: str
    thread_key: str
    reason: str = ""

    def text(self) -> str:
        """Phrase what the fresh daemon says on the requesting thread.

        Returns:
            The success message.
        """
        detail = f" ({self.reason})" if self.reason else ""
        return f"✅ restart success — back up{detail}"


def write_stamped(path: Path, fields: dict[str, Any]) -> None:
    """Write a notice for the next boot, stamped now.

    Args:
        path: The notice's file; its folder is created if missing.
        fields: What it says.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**fields, "written_at": time.time()}))


def take_stamped[T](path: Path, parse: Callable[[dict[str, Any]], T]) -> T | None:
    """Read and consume a notice :func:`write_stamped` left.

    Args:
        path: The notice's file.
        parse: Turns its fields into the notice; may raise on bad ones.

    Returns:
        The notice, or ``None`` when there is none, or it expired or is
        unreadable. The file is always removed.
    """
    if not path.exists():
        return None
    # Always removed below: a notice this boot won't report is one no later
    # boot should report either.
    notice = None
    try:
        data = json.loads(path.read_text())
        age = time.time() - float(data.get("written_at", 0.0))
        # A stamp from the future (or NaN) would never expire.
        if not 0 <= age <= NOTICE_TTL_SECONDS:
            logger.warning("dropping %s written %.0fs ago", path.name, age)
        else:
            notice = parse(data)
    except Exception:
        # A corrupt notice is dropped, not raised: it must never block a boot.
        logger.exception("unreadable notice at %s", path)
    path.unlink()
    return notice


def write_restart_notice(folder: Path, notice: RestartNotice) -> None:
    """Record the requesting thread, stamped now.

    Call it at the exec, not when the restart is requested, so the window in
    which an unrelated boot could claim it stays tiny.

    Args:
        folder: Where the notice is kept.
        notice: The notice to write.
    """
    write_stamped(folder / RESTART_NOTICE, asdict(notice))


def take_restart_notice(folder: Path) -> RestartNotice | None:
    """Read and consume the restart notice.

    Args:
        folder: Where the notice is kept.

    Returns:
        The notice, or ``None`` when no restart is owed a report or it expired
        or is unreadable. The file is always removed.
    """
    return take_stamped(
        folder / RESTART_NOTICE,
        lambda data: RestartNotice(
            channel=str(data["channel"]),
            thread_key=str(data["thread_key"]),
            reason=str(data.get("reason", "")),
        ),
    )
