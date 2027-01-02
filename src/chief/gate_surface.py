"""Where the gate's output lands: approval cards and the announce line.

``card_surface`` decides where a card shows. Announcements go to the calling
thread's own surface, and never to a non-owner: nothing is auto-sent to one (PRD
#308). Only an owner answer resolves a card (the dispatcher's
``resolve_approval`` checks the sender), so a stranger can't approve either.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack
from typing import Any

from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.approval_tools import CardOutcomes, outcome_pair
from chief.approvals import Answer, Approval, Card, Settled
from chief.card_surface import CardSurface
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.gate import Announce, AskApproval, ParkApproval, Settle
from chief.gate_cards import Parked
from chief.gate_outcomes import Outcome, unsaved
from chief.policy import Audience
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# Stores a closed card's outcome pair in (channel, thread), says so, and runs its turn.
DeliverOutcome = Callable[
    [str, str, list[dict[str, Any]], Callable[[], None]], Awaitable[None]
]


def owner_notifier(
    dispatcher: Dispatcher, target: tuple[str, str]
) -> Callable[[str], Awaitable[None]]:
    """Build a sender of one core notice to the owner's surfaces.

    It goes to the primary surface and, when that is not the web, to the web
    cockpit too. Best effort: a send failure is logged, not raised.

    Args:
        dispatcher: Resolves the channels' adapters.
        target: The ``(channel, thread)`` of the owner's primary surface.

    Returns:
        An async callable taking the notice text.
    """
    targets = [target]
    if target[0] != WEB_CHANNEL:
        targets.append((WEB_CHANNEL, "web:main"))

    async def notify(text: str) -> None:
        for channel, thread in targets:
            try:
                await dispatcher.adapter(channel).send(thread, text)
            except Exception:
                logger.exception("failed to send an owner notice on %s", channel)

    return notify


def approval_asker(cards: CardSurface) -> AskApproval:
    """Build the blocking card path.

    Used by the gate on cli threads, and by ``schedule``'s command creation and
    ``session``'s hide list.

    Args:
        cards: Shows the card to the owner.

    Returns:
        An async callable taking the tool context and the question by card
        number, returning the owner's verdict.
    """

    async def ask(
        ctx: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        send = cards.sender(ctx)
        opened: list[Card] = []

        async def send_and_note(card: Card) -> None:
            opened.append(card)
            await send(card)

        try:
            answer = await cards.approvals.ask(
                ctx.thread_key, question, send_and_note, call=call
            )
        except asyncio.CancelledError:
            # The turn was stopped while it waited: take the card off the page.
            if opened:
                cards.closed(opened[0], Settled.WITHDRAWN.value)
            raise
        cards.closed(opened[0], answer.value)
        return answer

    return ask


def approval_parker(
    cards: CardSurface,
    outcomes: CardOutcomes,
    deliver: DeliverOutcome,
    outside_turn: Callable[[], AbstractContextManager[None]],
) -> ParkApproval:
    """Build the non-blocking card path the gate takes on web and iMessage threads.

    The card reaches the owner as :func:`approval_asker`'s does. When it closes,
    the call is settled, its outcome recorded for ``approval_result`` and
    delivered into the calling thread (a subagent's card: its parent's) as a
    synthetic tool result, never as a message the owner could have typed. A held
    card that closes was never on a page, and its leader is told if it expired.

    Args:
        cards: Shows the card to the owner.
        outcomes: Where each closed card's outcome is kept for ``approval_result``.
        deliver: Stores the outcome pair in the thread and runs the turn it owes.
        outside_turn: Keeps a restart waiting from a card's closing until its
            outcome is stored.

    Returns:
        An async callable that parks a card; see ``gate_cards.ParkApproval``.
    """

    async def tell(
        ctx: ToolContext, card: Card, outcome: Outcome, stored: Callable[[], None]
    ) -> None:
        outcomes.record(ctx.thread_key, card.id, outcome.text)
        pair = outcome_pair(card.id, outcome)
        await deliver(ctx.channel, ctx.thread_key, pair, stored)

    async def follow_up(
        ctx: ToolContext, card: Card, call: str, settle: Settle
    ) -> None:
        # Let go before the outcome's own turn, which may itself fire the restart.
        counted = ExitStack()
        try:
            resolution = await card.future
            counted.enter_context(outside_turn())
            cards.approvals.taken(card.id)
            if isinstance(resolution, Answer):
                # The answer is saved before the card shows closed or the call runs.
                try:
                    await cards.approvals.keep(card.id, resolution.verdict)
                except Exception:
                    logger.exception("could not save the answer to card #%d", card.id)
                    failed = unsaved(card.id, call)
                    if not card.held:
                        cards.closed(card, failed.verdict)
                    await tell(ctx, card, failed, counted.close)
                    return
            closed = (
                resolution.verdict if isinstance(resolution, Answer) else resolution
            )
            if not card.held:
                cards.closed(card, closed.value)
            elif resolution is Settled.EXPIRED:
                await cards.lapsed(card)
            outcome = await settle(card.id, resolution)
            if resolution is Settled.WITHDRAWN:
                # Chief's own doing: nothing to tell its thread, so forget the card.
                outcomes.record(ctx.thread_key, card.id, outcome.text)
                await cards.approvals.finish(card.id)
            else:
                await tell(ctx, card, outcome, counted.close)
        except Exception:
            logger.exception(
                "parked approval #%d on %s failed", card.id, ctx.thread_key
            )
        finally:
            counted.close()
            cards.approvals.taken(card.id)
            # A failed settle must not leave the card "waiting" for good.
            outcomes.settled(card.id)

    async def park(
        ctx: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        send = cards.sender(ctx, notice)
        card = await cards.approvals.park(ctx.thread_key, question, send, call=call)
        outcomes.parked(card)
        cards.approvals.follow(asyncio.create_task(follow_up(ctx, card, call, settle)))
        return Parked(card.id, card.held)

    return park


def channel_announcer(dispatcher: Dispatcher, audience: Audience) -> Announce:
    """Build an announcer for starting tool calls on the thread's own surface.

    Args:
        dispatcher: Resolves channel adapters.
        audience: Tells whether a thread's surface is the owner's.

    Returns:
        An async callable that sends the text on owner surfaces only.
    """

    async def announce(ctx: ToolContext, text: str) -> None:
        # An iMessage thread is a phone's text thread: a "⚙ tool args" text per
        # call is noise there. It shows only approval cards (#367), refusals
        # included; the cockpit's tool ticks still show the work. They do on a web
        # thread too, where the text would read as one of chief's replies.
        if ctx.channel in (IMESSAGE_CHANNEL, WEB_CHANNEL):
            return
        # Never on a non-owner surface: it would leak the agent's work to a stranger.
        if audience(ctx.channel, ctx.thread_key):
            await dispatcher.adapter(ctx.channel).send(ctx.thread_key, text)

    return announce
