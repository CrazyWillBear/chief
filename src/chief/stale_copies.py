"""Telling the owner an edited package classifier is out of date.

Boot keeps an edited copy and says so once per shipped version: the notice goes
into the primary thread's history, which outlives a closed browser, and is sent
live best effort.
"""

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # the runtime import is lazy, as in entrypoint.report_restart.
    from chief.daemon import App

logger = logging.getLogger(__name__)

#: Filename, in the data dir, of the shipped hash each notice was sent at.
MARKER_FILE = "stale-copies.json"


async def report_stale_copies(
    app: "App", data_dir: Path, kept: list[tuple[str, Path]]
) -> None:
    """Tell the owner each edited classifier that this release did not update.

    A copy is reported once per shipped version: the marker records the hash of
    the shipped file each was last reported at. A copy is marked only once its
    notice is in the primary thread's history. A failure there is logged, and a
    thread with a tool call still unanswered (a turn a crash cut off) waits for
    a boot where it has none, so the notice never lands between a call and its
    result. Either way the notice is retried on the next boot.

    Args:
        app: The running daemon, whose store and adapters carry the notice.
        data_dir: Directory holding the marker.
        kept: ``(instance-relative path, shipped copy)`` for each edited copy.
    """
    if not kept:
        return
    marker = data_dir / MARKER_FILE
    told = _read_marker(marker)
    changed = False
    for instance_path, shipped in kept:
        digest = hashlib.sha256(shipped.read_bytes()).hexdigest()
        if told.get(instance_path) == digest:
            continue
        text = (
            f"`{instance_path}` differs from the shipped copy, so this release did "
            "not update it. Compare it with the shipped copy in the package and "
            "merge by hand."
        )
        if await _tell(app, text):
            told[instance_path] = digest
            changed = True
    if changed:
        _write_marker(marker, told)


async def _tell(app: "App", text: str) -> bool:
    """Record the notice in the primary thread, then send it live.

    Returns:
        True once the notice is recorded; a live send that fails is logged only.
        False when the thread has an unanswered tool call, or the record fails.
    """
    from chief.agent.manager import unanswered_calls
    from chief.owner import primary_target

    channel, thread = primary_target(app.config)
    try:
        if unanswered_calls(await app.store.load(thread)):
            logger.info(
                "%s has an unanswered tool call; the stale-copy notice waits", thread
            )
            return False
        await app.store.append(thread, [{"role": "assistant", "content": text}])
    except Exception:
        logger.exception("could not record the stale-copy notice in %s", thread)
        return False
    try:
        await app.dispatcher.adapter(channel).send(thread, text)
    except Exception:
        logger.exception("could not send the stale-copy notice on %s", channel)
    return True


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
