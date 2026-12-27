"""Stop notices: when a squad member's turn stops, its leader hears of it.

The notice is peer mail from the member, saved and woken like any ``send_msg``,
so the leader reads it in its next turn and need not poll. It is sent only when
the member owes it (see ``MessageStore.owes_report``), and never while the
member's stop is only a pause: an outcome is queued, mail is unread, or work is
still open (the notice then says what it waits on, and the final one follows).
Nothing is sent while the member's squad is stopped.
"""

import logging
from collections.abc import Sequence

from chief.adapters.base import PEER
from chief.agent.manager import SessionManager
from chief.approval_tools import CardOutcomes
from chief.approvals import Card
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.squads.roster import squad_of
from chief.squads.text import CHIEF
from chief.subagents.pool import SubagentPool

logger = logging.getLogger(__name__)

# Longer final texts are cut here, so one member's essay can't flood the leader.
NOTICE_TEXT_CHARS = 2_000


class StopNotices:
    """Sends a squad's leader a notice when one of its members stops."""

    def __init__(
        self,
        squads: SquadStore,
        store: MessageStore,
        manager: SessionManager,
        router: PeerRouter,
        pool: SubagentPool,
        outcomes: CardOutcomes,
    ) -> None:
        """Wire the notices to the services they read and send through.

        Args:
            squads: Finds the squad a member belongs to.
            store: Tells whether a member owes its leader a notice.
            manager: Finds a member's live session, its unread mail and channel.
            router: Saves each notice as mail and wakes the leader.
            pool: Lists a member's live subagents.
            outcomes: Lists a member's parked cards that have no outcome yet.
        """
        self._squads = squads
        self._store = store
        self._manager = manager
        self._router = router
        self._pool = pool
        self._outcomes = outcomes

    async def stopped(self, thread_key: str, text: str, failed: bool) -> None:
        """Send the member's leader a notice if this stop owes one.

        Args:
            thread_key: The member's thread, whose turn just stopped.
            text: What the turn ended with (the error text when it failed).
            failed: Whether the turn ended in an error.
        """
        # Read before the first await: an outcome queued now runs its own turn
        # next, so this stop is only a pause.
        session = self._manager.peek(thread_key)
        if session is not None and session.outcome_queued:
            return
        open_items = self._open_items(thread_key)
        squad = squad_of(await self._squads.all(), thread_key)
        if squad is None or squad.leader == thread_key:
            return
        # A stop is not the member's report: the leader was told of it already,
        # and a notice now would swallow the "finished" one after the resume.
        if await self._manager.stopped(thread_key):
            return
        if await self._manager.has_unread_mail(thread_key):
            return
        reason = "; ".join((["error"] if failed else []) + open_items) or "finished"
        report_as = f"{thread_key} ({reason})" if open_items else thread_key
        # Chief delivers the job of a temporary session the owner made.
        briefer = CHIEF if thread_key in squad.temporary else None
        if not await self._store.owes_report(
            thread_key, squad.leader, report_as, briefer
        ):
            return
        channel = await self._manager.channel(squad.leader)
        if channel is None:
            logger.warning(
                "no channel for leader %s; stop notice dropped", squad.leader
            )
            return
        message = PeerMessage(
            new_id(),
            report_as,
            squad.leader,
            _body(thread_key, reason, text),
            squad_key=squad.key,
        )
        await self._router.deliver(message, channel, render(message, "chief"), PEER)

    def _open_items(self, thread_key: str) -> list[str]:
        # Read now: a held call the leader has escalated is waiting on the owner.
        items = card_items(self._outcomes.waiting(thread_key))
        # Ending ones too: until its result is saved, unread mail can't show it.
        if self._pool.live(thread_key, ending=True):
            items.append("subagents still running")
        return items


def card_items(cards: Sequence[Card], held_as: str = "held call") -> list[str]:
    """Name a session's open cards: its held calls apart from those asked.

    Args:
        cards: The cards, oldest first.
        held_as: What to call the held ones.
    """
    held = [f"#{card.id}" for card in cards if card.held]
    asked = [f"#{card.id}" for card in cards if not card.held]
    items = []
    if held:
        items.append(f"{held_as} " + ", ".join(held))
    if asked:
        items.append("waiting for approval " + ", ".join(asked))
    return items


def _body(thread_key: str, reason: str, text: str) -> str:
    shown = text if len(text) <= NOTICE_TEXT_CHARS else text[:NOTICE_TEXT_CHARS] + "…"
    return (
        f"Member {thread_key} stopped: {reason}.\n"
        f"Its final text:\n{shown or '(none)'}\n"
        "(Automatic notice. Message it only if there is more for it to do.)"
    )
