"""Images in a transcript: stored as file paths, sent as data URLs.

A user message that carries photos keeps only their paths under
:data:`IMAGES_KEY`, so the persisted transcript stays small and a photo is one
file, not a base64 blob copied into every row. Only the call that actually
sends a model the transcript (``model_call``) loads them, as OpenAI-style
``image_url`` content parts; every other reader (token estimates, the
compaction summarizer, hooks) sees a ``[photo]`` stub instead.
"""

import base64
import logging
import os
from pathlib import Path
from typing import Any

from chief.private_file import anchored, open_resolved, read_regular

logger = logging.getLogger(__name__)

IMAGES_KEY = "images"
# Set on a user message injected into a running turn (inbox follow-ups, peer
# relays, subagent messages): it joins that turn, it does not start a new one.
INJECTED_KEY = "injected"
# The ``peer_messages`` row a user message was read from: storing the message
# marks that row delivered, in the same commit (``MessageStore.append``).
MAIL_ID_KEY = "mail_id"
# Set on an approval card's outcome message: the card whose ``open_cards`` row is
# forgotten in the same commit that stores the outcome (``MessageStore.append``).
CARD_ID_KEY = "card_id"
# Set on a context-hook message: host-written automated context, never shown as
# the owner's words; the key itself is never sent to a model.
HOOK_KEY = "hook"
# Set beside ``HOOK_KEY`` on the message naming a squad session's open tasks and
# their notes. Any member can write a note, so no pre_tool hook is shown it.
TASKS_KEY = "tasks"
# Set on a squad's group chat block (``chief.squads.group_text``), to which kind it
# is: GROUP_NEW for a post that woke the reader, GROUP_EARLIER for the context before.
GROUP_KEY = "group"
GROUP_NEW = "new"
GROUP_EARLIER = "earlier"
# Set on the mail a leader reads as a note (``wake=False``): it starts no turn and
# gives the work of its turn to nobody.
NOTE_KEY = "note"
# Set on an assistant message chief wrote, not the model (an approval outcome's
# tool call): its value is the cockpit label. It starts a turn like a user
# message does, and a model is never shown it.
SYNTHETIC_KEY = "synthetic"
# Set on an assistant message whose text the host sent nowhere (an iMessage
# thread the owner reads only through ``text_owner``).
UNSENT_KEY = "unsent"
# Set on an assistant message that records a notice from chief itself (a restart's
# "back up"): it is not a turn, so it never ends or starts one.
NOTICE_KEY = "notice"
# Set on the result of a call that texted the owner: when its send began, in epoch
# seconds. That comes before Messages dates the text, so a phone read reaches it.
SENT_AT_KEY = "sent_at"
# What a stored message is, for chief's own use: never sent to a model.
STORED_ONLY_KEYS = (
    IMAGES_KEY,
    INJECTED_KEY,
    HOOK_KEY,
    TASKS_KEY,
    SYNTHETIC_KEY,
    MAIL_ID_KEY,
    GROUP_KEY,
    NOTE_KEY,
    CARD_ID_KEY,
    UNSENT_KEY,
    NOTICE_KEY,
    SENT_AT_KEY,
)
# A flat per-image estimate for the compaction threshold: a ~1568px photo is
# about 1.6k tokens to Claude; counting its base64 (~400k chars) would trip
# compaction on the first picture.
IMAGE_TOKENS = 1_600
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # the provider-side cap for one image
# Photos loaded per model call, newest first; older ones read as stubs. Keeps a
# photo-heavy thread under request-size and per-request image caps.
MAX_LOADED = 8
MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
STUB = "[photo]"
OLD_STUB = "[photo, shown on an earlier turn]"
MISSING = "[photo no longer available]"


def with_images(
    content: str, paths: list[str], load: int | None
) -> str | list[dict[str, Any]]:
    """Return ``content`` plus its photos.

    Args:
        content: The message text.
        paths: Stored photo paths, oldest first.
        load: ``None`` when the reader loads no photos (token estimates, the
            summarizer): all read as :data:`STUB`. Otherwise how many of the
            newest to load as content parts; ``0`` means they arrived on an
            earlier turn and all read as :data:`OLD_STUB`, in a plain string.

    Returns:
        A string, or a list of OpenAI-style content parts when any photo loads.
    """
    if load is None:
        return " ".join([content, *(STUB for _ in paths)]).strip()
    if load <= 0:
        return " ".join([content, *(OLD_STUB for _ in paths)]).strip()
    stubbed = len(paths) - min(load, len(paths))
    parts: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": " ".join(
                [content or STUB, *(STUB for _ in range(stubbed))]
            ).strip(),
        }
    ]
    for path in paths[stubbed:]:
        url = _data_url(Path(path))
        if url is None:
            parts.append({"type": "text", "text": MISSING})
        else:
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def _data_url(path: Path) -> str | None:
    """Read the image at ``path`` as a base64 data URL.

    Args:
        path: Image file.

    Returns:
        The data URL, or ``None`` when the file is gone, unreadable, too big, or
        not a type a model takes.
    """
    media = MEDIA_TYPES.get(path.suffix.lower())
    if media is None:
        return None
    try:
        # The folder is one the shell can write, so no link in it is followed.
        fd = open_resolved(anchored(path), os.O_RDONLY | os.O_NONBLOCK)
        raw = read_regular(fd, path)
    except OSError:
        logger.warning("transcript image %s unreadable", path)
        return None
    if len(raw) > MAX_IMAGE_BYTES:
        logger.warning("transcript image %s over %d bytes", path, MAX_IMAGE_BYTES)
        return None
    return f"data:{media};base64,{base64.b64encode(raw).decode('ascii')}"


def loadable(messages: list[dict[str, Any]]) -> dict[int, int]:
    """Pick the photos to load: only those of the turn they arrived on.

    The arrival turn is the one started by the newest user message that is not
    injected (a message marked :data:`INJECTED_KEY` was added mid-turn by the
    inbox, so it joins the running turn instead of ending it) or the newest
    assistant message marked :data:`SYNTHETIC_KEY` (an outcome turn has no user
    message). Photos on that
    message load (newest :data:`MAX_LOADED` of them) for every call of the turn,
    tool rounds and injected messages included. Once a later turn-starting user
    message exists (the next owner message, or a scheduled or monitor wake),
    they read as stubs, so an old photo is neither replayed on every call nor
    mistaken for a new one (#340). Injected messages themselves may carry
    photos; those load only while no later turn has started.

    Args:
        messages: Stored transcript.

    Returns:
        ``{message index: photos to load}``; every other photo is a stub.
    """
    start = next(
        (i for i in range(len(messages) - 1, -1, -1) if _starts_turn(messages[i])),
        None,
    )
    if start is None:
        return {}
    # Photos of the starting message and of anything injected after it share
    # the one cap, newest first.
    budget = MAX_LOADED
    picked: dict[int, int] = {}
    for i in range(len(messages) - 1, start - 1, -1):
        count = len(messages[i].get(IMAGES_KEY) or ())
        if messages[i].get("role") != "user" or not count or budget <= 0:
            continue
        picked[i] = min(count, budget)
        budget -= picked[i]
    return picked


def _starts_turn(message: dict[str, Any]) -> bool:
    user = message.get("role") == "user" and not message.get(INJECTED_KEY)
    return user or bool(message.get(SYNTHETIC_KEY))


def image_count(messages: list[dict[str, Any]]) -> int:
    """Return how many photos a model call would load (see :func:`loadable`).

    Args:
        messages: Stored transcript.
    """
    return sum(loadable(messages).values())
