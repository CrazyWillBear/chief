"""Where the gate's output lands: approval cards and the announce line.

An owner thread gets its card and announcements on its own surface, as ever.
A thread whose surface reaches a non-owner (a stranger's 1:1, a group) gets
neither there — nothing is auto-sent to a non-owner (PRD #308). Its card
renders only in the web cockpit (the hub tap, replayed to a late watcher by
``/events``), and a one-line pointer on the owner's primary surface makes sure
the owner notices it. Only an owner answer resolves a card (the dispatcher's
``resolve_approval`` checks the sender), so the stranger can't approve either.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from chief.agent.silent_tool import IMESSAGE_CHANNEL
from chief.approval_tools import CardOutcomes, outcome_pair
from chief.approvals import (
    Answer,
    Approval,
    ApprovalBroker,
    Card,
    SendCard,
    Settled,
)
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.gate import Announce, AskApproval, ParkApproval, Settle
from chief.policy import Audience
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# Stores a closed card's outcome pair in (channel, thread) and runs its turn.
DeliverOutcome = Callable[[str, str, list[dict[str, Any]]], Awaitable[None]]
# Tells the owner a card is waiting in a thread they can't answer on.
Pointer = Callable[[str], Awaitable[None]]


def _pointer_text(thread_key: str) -> str:
    """Build the one-line pointer for a card raised in a non-owner thread.

    Args:
        thread_key: Thread the card is waiting in.

    Returns:
        The pointer text.
    """
    return f"approval pending in thread {thread_key} — answer in the web cockpit"


def card_pointer(dispatcher: Dispatcher, target: tuple[str, str]) -> Pointer:
    """Build a sender of :func:`_pointer_text` to the owner's primary surface.

    Best effort: a send failure is logged, not raised.

    Args:
        dispatcher: Resolves the target channel's adapter.
        target: The ``(channel, thread)`` of the owner's primary surface.

    Returns:
        An async callable taking the non-owner thread key.
    """
    channel, thread = target

    async def point(thread_key: str) -> None:
        # A dead primary channel must not turn the card into a failed tool call;
        # the card still waits in the cockpit.
        try:
            await dispatcher.adapter(channel).send(thread, _pointer_text(thread_key))
        except Exception:
            logger.exception("failed to send the card pointer for %s", thread_key)

    return point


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


def _card_sender(
    dispatcher: Dispatcher,
    ctx: ToolContext,
    audience: Audience | None,
    pointer: Pointer | None,
) -> SendCard:
    """Build the delivery of one context's card to the owner's surfaces."""
    tk = ctx.thread_key
    owner_surface = audience is None or audience(ctx.channel, tk)

    async def send_and_card(card: Card) -> None:
        dispatcher.tapped(
            tk,
            {
                "type": "approval",
                "thread": tk,
                "id": card.id,
                "question": card.question,
            },
        )
        if not owner_surface:
            if pointer is not None:
                await pointer(tk)
        elif ctx.channel != WEB_CHANNEL:  # web's card above is enough (#267)
            await dispatcher.adapter(ctx.channel).send(tk, card.question)

    return send_and_card


def _tap_resolved(
    dispatcher: Dispatcher, thread_key: str, card_id: int, verdict: str
) -> None:
    """Tell a tapped client the card is closed."""
    dispatcher.tapped(
        thread_key,
        {
            "type": "approval_resolved",
            "thread": thread_key,
            "id": card_id,
            "verdict": verdict,
        },
    )


def approval_asker(
    dispatcher: Dispatcher,
    approvals: ApprovalBroker,
    audience: Audience | None = None,
    pointer: Pointer | None = None,
) -> AskApproval:
    """Build the blocking card path.

    The card is mirrored to any dashboard client tapped into the calling thread
    (#267), and sent on the thread's own surface only when that surface is the
    owner's; a non-owner thread gets ``pointer`` instead. Used by the gate on cli
    threads, and by ``schedule``'s command creation and ``session``'s hide list.

    Args:
        dispatcher: Taps web clients and resolves channel adapters.
        approvals: Broker that waits for the owner's answer.
        audience: Tells whether a thread's surface is the owner's; None treats
            every thread as the owner's (unit-test wiring).
        pointer: Notifies the owner of a card raised in a non-owner thread.

    Returns:
        An async callable taking the tool context and the question by card
        number, returning the owner's verdict.
    """

    async def ask(ctx: ToolContext, question: Callable[[int], str]) -> Approval:
        send = _card_sender(dispatcher, ctx, audience, pointer)
        card_id = 0

        async def send_and_note(card: Card) -> None:
            nonlocal card_id
            card_id = card.id
            await send(card)

        answer = await approvals.ask(ctx.thread_key, question, send_and_note)
        _tap_resolved(dispatcher, ctx.thread_key, card_id, answer.value)
        return answer

    return ask


def approval_parker(
    dispatcher: Dispatcher,
    approvals: ApprovalBroker,
    outcomes: CardOutcomes,
    deliver: DeliverOutcome,
    audience: Audience | None = None,
    pointer: Pointer | None = None,
) -> ParkApproval:
    """Build the non-blocking card path the gate takes on web and iMessage threads.

    The card reaches the owner as :func:`approval_asker`'s does. When it closes,
    the call is settled, its outcome recorded for ``approval_result`` and
    delivered into the card's thread (a subagent's card: its parent's) as a
    synthetic tool result, never as a message the owner could have typed.

    Args:
        dispatcher: Taps web clients and resolves channel adapters.
        approvals: Broker holding the open cards.
        outcomes: Where each closed card's outcome is kept for ``approval_result``.
        deliver: Stores the outcome pair in the thread and runs the turn it owes.
        audience: Tells whether a thread's surface is the owner's; None treats
            every thread as the owner's (unit-test wiring).
        pointer: Notifies the owner of a card raised in a non-owner thread.

    Returns:
        An async callable that parks a card and returns its number.
    """
    # Referenced here so a follow-up isn't collected while its card is open.
    follow_ups: set[asyncio.Task[None]] = set()

    async def follow_up(ctx: ToolContext, card: Card, settle: Settle) -> None:
        try:
            resolution = await card.future
            closed = (
                resolution.verdict if isinstance(resolution, Answer) else resolution
            )
            _tap_resolved(dispatcher, ctx.thread_key, card.id, closed.value)
            outcome = await settle(card.id, resolution)
            outcomes.record(ctx.thread_key, card.id, outcome.text)
            # A withdrawn card is chief's own doing: nothing to tell its thread.
            if resolution is not Settled.WITHDRAWN:
                await deliver(
                    ctx.channel, ctx.thread_key, outcome_pair(card.id, outcome)
                )
        except Exception:
            logger.exception(
                "parked approval #%d on %s failed", card.id, ctx.thread_key
            )

    async def park(
        ctx: ToolContext, question: Callable[[int], str], settle: Settle
    ) -> int:
        send = _card_sender(dispatcher, ctx, audience, pointer)
        card = await approvals.park(ctx.thread_key, question, send)
        task = asyncio.create_task(follow_up(ctx, card, settle))
        follow_ups.add(task)
        task.add_done_callback(follow_ups.discard)
        return card.id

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
