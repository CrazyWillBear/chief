"""Squad notices: when a member stops, or goes quiet, its leader hears of it.

A session outside a squad, with a proxy, is heard by its proxy instead (see
``hearer_of``). A session that asked to be told when another stops gets one notice
for that stop, which says what stopped and why but not its words (``_answer_asks``).

A stop notice is peer mail from the member, saved and woken like any ``send_msg``,
so the leader reads it in its next turn and need not poll. It is sent only when
the member owes it (see ``MessageStore.owes_report``), and never while the
member's stop is only a pause: an outcome is queued or mail is unread. A pause
for other open work says what it waits on, and the final stop follows. A leader
paused for its members says nothing, unless its turn failed: the finish is told
once they are done (see ``StopNotices.settled``).

A quiet notice (``QuietNotices``) covers a member that goes silent mid-work: it
runs a tool or waits on the model with nothing arriving, or it stopped after work
its leader never heard of. A quiet notice is never sent for a member of a stopped
squad.
"""

import logging
import time
from collections.abc import Awaitable, Callable, Sequence

from chief.adapters.base import OWNER, PEER, SYSTEM
from chief.agent.activity import Activity, read_activity
from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.approval_tools import CardOutcomes
from chief.approvals import Card
from chief.peers.envelope import CHIEF, PeerMessage, mail_row, new_id, render
from chief.peers.router import PeerRouter
from chief.peers.trust import as_result
from chief.periodic import Periodic
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.store import MessageStore
from chief.squads.roster import squad_of
from chief.squads.stall import busy
from chief.squads.text import cut_text
from chief.subagents.pool import SubagentPool

logger = logging.getLogger(__name__)

# Longer final texts are cut here, so one member's essay can't flood the leader.
_NOTICE_TEXT_CHARS = 2_000
# A member quiet for longer than this is left alone: its work is long over.
QUIET_CUTOFF_SECONDS = 24 * 60 * 60
# How often the quiet check runs; a notice may come up to this late.
_QUIET_TICK_SECONDS = 60


def hearer_of(squad: Squad | None, thread: str, proxy: str | None) -> str | None:
    """Name the session that hears of a session's stop, or of it going quiet.

    A squad member's leader hears; any other session's proxy does, if it has one.

    Args:
        squad: The squad the session leads or belongs to, if any.
        thread: The session.
        proxy: The session that speaks to the owner for it, if any.

    Returns:
        The thread key of the session that hears, or None for nobody.
    """
    if squad is not None and thread in squad.members:
        return squad.leader
    return proxy


def _member_squad_key(squad: Squad | None, thread: str) -> str | None:
    """Name the squad a session is a member of, for the notice's tag (else None)."""
    return squad.key if squad is not None and thread in squad.members else None


def _noun(squad_key: str | None) -> str:
    """Call a session "Member" only when it is a squad member, else "Session"."""
    return "Member" if squad_key is not None else "Session"


async def _members_working(
    manager: SessionManager,
    has_subagents: Callable[[str], bool],
    cards: Callable[[str], Sequence[Card]],
    squad: Squad,
) -> bool:
    """Whether a squad's member is at work: busy, or with mail still to read."""
    for member in squad.members:
        if busy(manager, has_subagents, cards, member, held=True):
            return True
        if await manager.has_unread_mail(member):
            return True
    return False


class StopNotices:
    """Tells who hears of a session's stop, and anyone who asked to be told of it."""

    def __init__(
        self,
        squads: SquadStore,
        store: MessageStore,
        manager: SessionManager,
        router: PeerRouter,
        pool: SubagentPool,
        outcomes: CardOutcomes,
        cards: Callable[[str], Sequence[Card]],
        idle: Callable[[Sequence[str]], Awaitable[bool]],
    ) -> None:
        """Wire the notices to the services they read and send through.

        Args:
            squads: Finds the squad a member belongs to.
            store: Tells whether a member owes its leader a notice.
            manager: Finds a member's live session, its unread mail and channel.
            router: Saves each notice as mail and wakes the leader.
            pool: Lists a member's live subagents.
            outcomes: Lists a member's parked cards that have no outcome yet.
            cards: Lists a member's open cards, as the stall reminder does.
            idle: Says whether nothing in the squad is running or waiting.
        """
        self._squads = squads
        self._store = store
        self._manager = manager
        self._router = router
        self._pool = pool
        self._outcomes = outcomes
        self._cards = cards
        self._idle = idle
        # A leader whose stop waited on its members, with the stop it had: it is
        # judged again by settled(). Memory only, so a restart drops it.
        self._waiting: dict[str, tuple[str, bool]] = {}

    async def stopped(self, thread_key: str, text: str, failed: bool) -> None:
        """Send the session's hearer a notice if this stop owes one, and tell asks.

        Args:
            thread_key: The session whose turn just stopped.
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
        # A leader is not finished while its members work on what it gave them.
        waits = False
        if squad is not None and squad.leader == thread_key:
            self._waiting.pop(thread_key, None)
            waits = await _members_working(
                self._manager, self._subagents_live, self._cards, squad
            )
            if waits:
                open_items.append("members still working")
                self._waiting[thread_key] = (text, failed)
        if await self._manager.has_unread_mail(thread_key):
            return
        # A held turn of a stopped squad is no stop; a finished session's is.
        stopped = await self._manager.stopped(thread_key)
        told = None
        # A stop is not the session's report: its hearer was told of it already,
        # and a notice now would swallow the "finished" one after the resume.
        # A leader's pause for its members is not told either, unless its turn
        # failed: settled() reports the finish once they are done.
        if not stopped and (failed or not waits):
            told = await self._notify(thread_key, squad, open_items, text, failed)
        # Open work makes this a pause, not the stop an asker waits for.
        finished = await self._squads.finished.get(thread_key) is not None
        if not open_items and (not stopped or finished):
            await self._answer_asks(thread_key, failed, told)

    async def settled(self, member: str) -> None:
        """Judge again a leader whose stop waited on this member, once all are idle.

        Args:
            member: A session whose stop has just been handled.
        """
        squad = squad_of(await self._squads.all(), member)
        if squad is None or squad.leader == member or squad.leader not in self._waiting:
            return
        if not await self._idle([squad.leader, *squad.members]):
            return
        # Another member's stop may have judged the leader while this one waited.
        pending = self._waiting.pop(squad.leader, None)
        if pending is None:
            return
        await self.stopped(squad.leader, *pending)

    async def _notify(
        self,
        thread_key: str,
        squad: Squad | None,
        open_items: list[str],
        text: str,
        failed: bool,
    ) -> str | None:
        """Send the session's hearer a stop notice if one is owed.

        Returns:
            The hearer the notice went to, or None when none was sent.
        """
        proxy = (await self._squads.proxies()).get(thread_key)
        hearer = hearer_of(squad, thread_key, proxy)
        if hearer is None:
            return None
        reason = "; ".join((["error"] if failed else []) + open_items) or "finished"
        report_as = f"{thread_key} ({reason})" if open_items else thread_key
        # The owner gives the job to a temporary session made without the leader.
        briefer = OWNER if squad is not None and thread_key in squad.temporary else None
        if not await self._store.owes_report(thread_key, hearer, report_as, briefer):
            return None
        # A stranger's stop carries its words, so it is stored as untrusted text.
        label = as_result(await self._router.label(thread_key, hearer))
        await send_notice(
            self._router,
            self._manager,
            hearer,
            _member_squad_key(squad, thread_key),
            report_as,
            _body(
                _noun(_member_squad_key(squad, thread_key)), thread_key, reason, text
            ),
            label,
        )
        return hearer

    async def _answer_asks(
        self, thread_key: str, failed: bool, told: str | None
    ) -> None:
        """Tell each session that asked, once, that this session has stopped.

        Args:
            thread_key: The session that stopped.
            failed: Whether its turn ended in an error.
            told: The hearer just sent the stop notice; it needs no second one.
        """
        asks = await self._store.watchers(thread_key)
        if not asks:
            return
        body = _ask_body(thread_key, "error" if failed else "finished")
        messages: list[PeerMessage] = []
        askers: set[str] = set()
        for ask in asks:
            # A deleted asker has no channel, so nothing is sent to it.
            if ask.sender in askers or ask.sender == told:
                continue
            askers.add(ask.sender)
            if await self._manager.channel(ask.sender) is not None:
                messages.append(PeerMessage(new_id(), CHIEF, ask.sender, body))
        rows = [mail_row(m, render(m, CHIEF), PEER) for m in messages]
        await self._store.answer_watches(asks, rows)
        for message in messages:
            await self._router.announce(CHIEF, message.row_id, [message.to])

    def _open_items(self, thread_key: str) -> list[str]:
        # Read now: a held call the leader has escalated is waiting on the owner.
        items = card_items(self._outcomes.waiting(thread_key))
        # Ending ones too: until its result is saved, unread mail can't show it.
        if self._subagents_live(thread_key):
            items.append("subagents still running")
        return items

    def _subagents_live(self, thread_key: str) -> bool:
        return bool(self._pool.live(thread_key, ending=True))


class QuietNotices(Periodic):
    """Tells a member's hearer once when a member goes quiet in the middle of work.

    A member is quiet once no output has arrived for ``quiet_seconds``. Then either
    it is running a tool or waiting on the model, or it stopped after work the
    leader never heard of. The notice is sent once per quiet spell: the next one
    waits until the member acts again. Nothing is sent for a member of a stopped
    squad, for a turn the owner typed to it (unless it runs and its member owes
    the leader a report), for a stopped member whose chat has others in it unless it
    owes the leader a report, for a turn not yet begun, for a stopped leader while its
    members work, or when the leader was already told of a call the member waits
    on.
    """

    def __init__(
        self,
        squads: SquadStore,
        store: MessageStore,
        router: PeerRouter,
        manager: SessionManager,
        cards: Callable[[str], Sequence[Card]],
        has_subagents: Callable[[str], bool],
        quiet_seconds: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Wire the check to the services it reads and sends through.

        Args:
            squads: The squads whose members are checked.
            store: Tells when a leader last heard from a member.
            router: Saves each notice as mail and wakes the leader.
            manager: Finds a member's live session and the leader's channel.
            cards: Lists a member's open approval cards and held calls.
            has_subagents: Tells whether a member has subagents running.
            quiet_seconds: How long a member must be quiet before it is reported;
                0 is off.
            clock: The wall clock in epoch seconds; a test injects its own.
        """
        super().__init__(_QUIET_TICK_SECONDS)
        self._squads = squads
        self._store = store
        self._router = router
        self._manager = manager
        self._cards = cards
        self._has_subagents = has_subagents
        self.set_quiet_seconds(quiet_seconds)
        self._clock = clock
        # Per member: the output last notified of, and the transcript last read
        # with the newest message it had then.
        self._told: dict[str, float] = {}
        self._transcripts: dict[str, tuple[float | None, Activity]] = {}

    def set_quiet_seconds(self, quiet_seconds: float) -> None:
        """Change how long a member must be quiet before it is reported.

        Args:
            quiet_seconds: The time; 0 turns the notices off.
        """
        self._quiet_seconds = quiet_seconds

    async def tick(self) -> None:
        """Check every squad member, and every proxied session, once."""
        if not self._quiet_seconds:
            return
        now = self._clock()
        squads = await self._squads.all()
        proxies = await self._squads.proxies()
        watched = list(
            dict.fromkeys(
                [m for squad in squads for m in squad.members] + list(proxies)
            )
        )
        self._told = {m: seen for m, seen in self._told.items() if m in watched}
        self._transcripts = {
            m: read for m, read in self._transcripts.items() if m in watched
        }
        for member in watched:
            squad = squad_of(squads, member)
            hearer = hearer_of(squad, member, proxies.get(member))
            if hearer is not None:
                key = _member_squad_key(squad, member)
                # A leader waits on its members: it is not quiet while they work.
                waits = (
                    squad is not None
                    and squad.leader == member
                    and await _members_working(
                        self._manager, self._has_subagents, self._cards, squad
                    )
                )
                await self._check(member, hearer, key, waits, now)

    async def _check(
        self, member: str, hearer: str, squad_key: str | None, waits: bool, now: float
    ) -> None:
        if await self._manager.stopped(member):
            return
        session = self._manager.peek(member)
        if session is None or not session.stamped:
            # Nothing live of its own: a session is not loaded just to look, so judge
            # the transcript, and only for a member due a notice.
            newest = await self._store.last_message_at(member)
            if newest is None or not self._due(newest, now):
                return
        activity = await self._activity(member, session)
        if activity.seen is None or not self._due(activity.seen, now):
            return
        # The owner's own work is not reported, unless it still runs and the member
        # owes its leader a report of it.
        if activity.typed and not (
            activity.running
            and await self._store.owes_report(member, hearer, f"{member} (quiet)")
        ):
            return
        # A turn still waiting for a free member slot has not begun.
        if session is not None and session.busy and not activity.running:
            return
        if waits and not activity.running:
            return
        if activity.running:
            # Its last output is the mark: one notice per quiet spell.
            if self._told.get(member) == activity.seen:
                return
        else:
            # An outsider's talk with it is work too, but not its leader's to hear of.
            label = await self._router.label(member, hearer)
            if label == SYSTEM and not await self._store.owes_report(
                member, hearer, f"{member} (quiet)"
            ):
                return
            # Stopped: its leader has heard of the work since it began (our own
            # notices count, as "<member> (...)" mail), so there is nothing new.
            heard = await self._store.heard_from(member, hearer)
            if activity.worked is None or (
                heard is not None and heard >= activity.worked
            ):
                return
        cards = self._cards(member)
        # The leader was told of a call this member waits on; it knows.
        if any(card.told_leader == hearer for card in cards):
            return
        if activity.running:
            doing = (
                f"running {activity.tool}" if activity.tool else "waiting on the model"
            )
        else:
            doing = "stopped without a word after its last work"
        extra = card_items(cards)
        if self._has_subagents(member):
            extra.append("subagents still running")
        reason = "; ".join([doing, *extra])
        # Re-read before sending: a member that output just now is not quiet.
        if await self._activity(member, session) != activity:
            return
        minutes = int((now - activity.seen) // 60)
        unit = "minute" if minutes == 1 else "minutes"
        body = (
            f"{_noun(squad_key)} {member} has been quiet for {minutes} {unit}: "
            f"{reason}.\n"
            "(Automatic notice. Nothing more is sent until it acts again.)"
        )
        await send_notice(
            self._router, self._manager, hearer, squad_key, f"{member} (quiet)", body
        )
        self._told[member] = activity.seen

    def _due(self, seen: float, now: float) -> bool:
        """Tell whether output last at ``seen`` leaves a member due a notice."""
        return self._quiet_seconds <= now - seen <= QUIET_CUTOFF_SECONDS

    async def _activity(self, member: str, session: Session | None) -> Activity:
        """Read a member's activity from its stamped session, else its transcript.

        A transcript is read again only once it has grown since the last read.
        """
        if session is not None and session.stamped:
            return await session.activity()
        newest = await self._store.last_message_at(member)
        known = self._transcripts.get(member)
        if known is not None and known[0] == newest:
            return known[1]
        activity = await read_activity(self._store, member)
        self._transcripts[member] = (newest, activity)
        return activity


async def send_notice(
    router: PeerRouter,
    manager: SessionManager,
    hearer: str,
    squad_key: str | None,
    report_as: str,
    body: str,
    label: str = PEER,
) -> None:
    """Send the session that hears of a member a notice from that member.

    Args:
        router: Saves the notice as mail and wakes the hearer.
        manager: Finds the hearer's channel.
        hearer: The session that hears (a squad's leader, or a proxy).
        squad_key: The squad the member belongs to, if it is a member.
        report_as: The sender the notice carries.
        body: The notice's text.
        label: The sender label it is stored with. ``SYSTEM`` frames the body as
            untrusted, for a member whose surface reaches a non-owner.
    """
    channel = await manager.channel(hearer)
    if channel is None:
        logger.warning("no channel for %s; notice dropped", hearer)
        return
    message = PeerMessage(new_id(), report_as, hearer, body, squad_key=squad_key)
    rendered = render(message, "chief", untrusted=label == SYSTEM)
    await router.deliver(message, channel, rendered, label)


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


def _body(who: str, thread_key: str, reason: str, text: str) -> str:
    shown = cut_text(text, _NOTICE_TEXT_CHARS)
    return (
        f"{who} {thread_key} stopped: {reason}.\n"
        f"Its final text:\n{shown or '(none)'}\n"
        "(Automatic notice. Message it only if there is more for it to do.)"
    )


def _ask_body(thread_key: str, reason: str) -> str:
    return (
        f"Session {thread_key} stopped: {reason}.\n"
        "You asked to be told when it next stopped. Its words are not sent here; "
        f"use send_msg to {thread_key} if you want them.\n"
        "(Automatic notice. You are told once.)"
    )
