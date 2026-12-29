"""Boot-side: tell the sessions whose approval cards a restart cut short.

A card the last process left open never ran its call. Its session is told once,
as an outcome, and a held card's leader too. A thread resumed at boot already gets
its replayed turn, so it is not told twice.
"""

import logging
from collections.abc import Awaitable, Callable, Container, Sequence

from chief.approval_tools import outcome_pair
from chief.card_surface import CardSurface
from chief.gate_outcomes import restarted
from chief.gate_surface import DeliverOutcome
from chief.persistence.open_cards import OpenCard, OpenCardStore

logger = logging.getLogger(__name__)

# The channel a thread was opened on, or None for an unknown thread.
Channel = Callable[[str], Awaitable[str | None]]


async def tell_dropped(
    cards_left: Sequence[OpenCard],
    *,
    resumed: Container[str],
    ledger: OpenCardStore,
    cards: CardSurface,
    channel: Channel,
    deliver: DeliverOutcome,
) -> None:
    """Tell each dropped card's session (and held leader), then forget the card.

    A card whose session fails to hear is logged and still forgotten, so a dead
    channel does not repeat the notice on every boot.

    Args:
        cards_left: The cards the last process left open, read before any new one.
        resumed: The threads whose replayed turn already covers them.
        ledger: Where the open cards are recorded.
        cards: Reaches a held card's leader.
        channel: Says which channel a thread is on.
        deliver: Runs the outcome in the session.
    """
    for card in cards_left:
        try:
            if card.held:
                await cards.dropped(card.thread_key, card.id, card.question)
            thread_channel = await channel(card.thread_key)
            if card.thread_key not in resumed and thread_channel is not None:
                outcome = restarted(card.id, card.question)
                pair = outcome_pair(card.id, outcome)
                await deliver(thread_channel, card.thread_key, pair)
        except Exception:
            logger.exception("failed to tell the session of dropped card #%d", card.id)
        await ledger.close(card.id)
