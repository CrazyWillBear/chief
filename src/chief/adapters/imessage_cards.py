"""Which of chief's messages (an approval card) a row reacts or replies to."""

import asyncio
import logging
import sqlite3
from pathlib import Path

from chief.adapters.imessage_map import BOT_PREFIX
from chief.adapters.imessage_store import own_text

logger = logging.getLogger(__name__)


async def card_text(db_path: Path, guid: str) -> str | None:
    """Read the message chief sent that a row reacts or replies to.

    Args:
        db_path: The ``chat.db`` the row was polled from.
        guid: The guid of the message reacted or replied to.

    Returns:
        Its text without the self-chat prefix, or None when chief sent no such
        message or the lookup failed.
    """
    try:
        text = await asyncio.to_thread(own_text, db_path, guid)
    except sqlite3.Error:
        logger.exception("imessage: card lookup in %s failed", db_path)
        return None
    return None if text is None else text.removeprefix(BOT_PREFIX)
