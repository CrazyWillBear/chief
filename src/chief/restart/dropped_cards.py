"""Boot-side: tell the sessions whose approval cards a restart cut short.

A card left open never ran its call, unless the owner's approval was saved: then it
may have partly run, or finished, and its result is unknown. Its session is told once,
as an outcome, and a held card's leader too. A session with several such cards hears of
them in one turn. Every session is told, even one whose replayed turn ran: that turn may
not be the one the card was parked in. The outcome's storing forgets the card, so a card
heard once is never heard again.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from chief.approval_tools import outcome_pair
from chief.card_surface import CardSurface
from chief.gate_outcomes import restarted
from chief.persistence.open_cards import OpenCard, OpenCardStore

logger = logging.getLogger(__name__)

# The channel a thread was opened on, or None for an unknown thread.
Channel = Callable[[str], Awaitable[str | None]]
# Stores outcome pairs in (channel, thread) and runs the turn they owe.
Deliver = Callable[[str, str, list[dict[str, Any]]], Awaitable[None]]


async def tell_dropped(
    cards_left: Sequence[OpenCard],
    *,
    ledger: OpenCardStore,
    cards: CardSurface,
    channel: Channel,
    deliver: Deliver,
) -> None:
    """Tell each dropped card's session (and held leader).

    A card is forgotten once its outcome is stored in its thread, or when its thread
    is gone. One whose session fails to hear is logged and kept for the next boot.

    Args:
        cards_left: The cards the last process left open, read before any new one.
        ledger: Where the open cards are recorded.
        cards: Reaches a held card's leader.
        channel: Says which channel a thread is on.
        deliver: Runs a session's outcomes in it.
    """
    owed: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for card in cards_left:
        try:
            if card.held:
                await cards.dropped(card.thread_key, card.id, card.call)
            thread_channel = await channel(card.thread_key)
            if thread_channel is None:
                await ledger.close(card.id)
            else:
                outcome = restarted(card.id, card.call, card.answer)
                pairs = owed.setdefault((thread_channel, card.thread_key), [])
                pairs.extend(outcome_pair(card.id, outcome))
        except Exception:
            logger.exception("failed to tell the session of dropped card #%d", card.id)
    for (thread_channel, thread_key), pairs in owed.items():
        try:
            await deliver(thread_channel, thread_key, pairs)
        except Exception:
            logger.exception("failed to tell %s of its dropped cards", thread_key)
