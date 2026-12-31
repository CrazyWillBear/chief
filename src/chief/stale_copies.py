"""Telling the owner, once, what a release left for them to settle.

Boot keeps an edited copy of a shipped file and says so once per shipped version
(once, for a core file no longer shipped). It also names, once per install, the
iMessage chats that now start on ``texting``. A notice goes into the primary thread's
history, which outlives a closed browser, and is sent live best effort.
"""

import hashlib
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chief.config.schema import TEXTING
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.policy import is_address

if TYPE_CHECKING:  # the runtime import is lazy, as in entrypoint.report_restart.
    from chief.daemon import App

logger = logging.getLogger(__name__)

#: Filename, in the data dir, of the shipped hash each notice was sent at.
MARKER_FILE = "stale-copies.json"
#: The marker's entry for the texting notice; no instance path is named so.
_TEXTING_TOLD = "chats-on-texting"


async def report_stale_copies(
    app: "App", data_dir: Path, kept: Sequence[tuple[str, Path | None]]
) -> None:
    """Tell the owner each edited copy this release did not update.

    Called once the boot's resumed turns have finished, so a resumed reply never
    follows the notice. A copy is reported once per shipped version: the marker
    records the hash of the shipped file each was last reported at. A core file
    no longer shipped is reported once. A copy is marked only once its notice is
    in the primary thread's history. A failure there is logged, and a thread the
    session refuses (a call or a turn's reply still unanswered) gets the notice
    on a later boot. Either way it is retried then.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
        kept: ``(instance-relative path, shipped copy)`` for each edited copy, or
            ``(instance-relative path, None)`` for each edited copy of a core file
            no longer shipped.
    """
    if not kept:
        return
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    changed = False
    for instance_path, shipped in kept:
        if shipped is None:
            digest = "removed"
            text = (
                f"This release no longer ships `{instance_path}`. Yours had been "
                "edited, so it was kept. The `squads` skill replaces it; delete "
                "yours if you no longer want it."
            )
        else:
            digest = hashlib.sha256(shipped.read_bytes()).hexdigest()
            text = (
                f"`{instance_path}` differs from the shipped copy, so this release "
                "did not update it. Compare it with the shipped copy in the package "
                "and merge by hand."
            )
        if told.get(instance_path) == digest:
            continue
        if await _tell(app, text):
            told[instance_path] = digest
            changed = True
    if changed:
        _write_marker(marker, told)


async def report_texting_chats(app: "App", data_dir: Path) -> None:
    """Tell the owner once which named iMessage chats now start on ``texting``.

    Those are the ones whose key is nobody's address and whose settings name no
    permission group. Nothing about them is changed. Like an edited copy, the notice is
    marked only once it is in the primary thread's history.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
    """
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    if _TEXTING_TOLD in told:
        return
    files = SessionFiles()
    chats = sorted(
        row["thread"]
        for row in await app.store.list_sessions()
        if row["channel"] == "imessage"
        and not is_address(row["thread"])
        and _names_no_list(files.tools(row["thread"]))
    )
    if not chats:
        return
    names = ", ".join(f"`{chat}`" for chat in chats)
    text = (
        "These iMessage chats are not a phone number, an email address or a group, "
        f"so they count as chats with other people and now start on the `{TEXTING}` "
        f"permission group, which has few tools: {names}. To change that, open the "
        "chat on the web page and pick another group under Tools and rules."
    )
    if await _tell(app, text):
        _write_marker(marker, {**told, _TEXTING_TOLD: "told"})


def _names_no_list(block: dict[str, object] | None) -> bool:
    """Whether a chat's ``tools`` block leaves its list to the default."""
    return block is None or (block is not LOCKED_TOOLS and "set" not in block)


async def _tell(app: "App", text: str) -> bool:
    """Post the notice in the primary thread; see ``Dispatcher.post_notice``."""
    from chief.owner import primary_target

    channel, thread = primary_target(app.config)
    return await app.dispatcher.post_notice(channel, thread, text)


def _read_marker(path: Path) -> dict[str, str]:
    try:
        loaded: Any = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("%s is unreadable; every edited copy is reported", path)
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(key): str(value) for key, value in loaded.items()}


def _write_marker(path: Path, told: dict[str, str]) -> None:
    try:
        path.write_text(json.dumps(told, sort_keys=True))
    except OSError:
        logger.exception("could not save %s; the owner may be told again", path)
