"""Boot phase for squads: the service, its tool, ``/squad`` and the web routes."""

import logging
from collections.abc import Awaitable, Callable, Sequence, Set
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from starlette.routing import Route

from chief.adapters.base import OWNER
from chief.approval_tools import CardOutcomes
from chief.approvals import ApprovalBroker, Card
from chief.boot.session_status import build_statuses
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.gate_surface import owner_notifier
from chief.home import code_dir
from chief.hooks.pretool import SessionMadeHook, covered, keeps_cards
from chief.owner import primary_target
from chief.peers.envelope import CHIEF, PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.board import BoardStore
from chief.persistence.db import SessionFactory
from chief.persistence.sidebar import SidebarOrder
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.persistence.worktrees import WorktreeStore
from chief.policy import owner_audience
from chief.recipients import Recipients
from chief.session_status import SessionStatuses
from chief.squads.board import Board
from chief.squads.board_tool import register_group_chat_tool
from chief.squads.cleanup import FinishedCleanup
from chief.squads.command import SquadCommand
from chief.squads.finish_tool import register_finish_tool
from chief.squads.finishing import Finishing
from chief.squads.instructions import sweep_instructions
from chief.squads.notices import QuietNotices, StopNotices
from chief.squads.repo_git import RepoGit
from chief.squads.seats import WEB_CHANNEL
from chief.squads.service import SquadService
from chief.squads.stall import StallReminder
from chief.squads.stopping import SquadStops
from chief.squads.task_tool import register_squad_task_tool
from chief.squads.tasks import TaskBoard
from chief.squads.text import short_name, subagent_problem
from chief.squads.tool_add import SquadAdder
from chief.squads.tools import register_squad_tool
from chief.squads.worktrees import Worktrees
from chief.subagents.pool import SubagentPool
from chief.tools.shell.service import ShellService
from chief.web.order_routes import build_order_routes
from chief.web.squad_page_routes import build_squad_page_routes
from chief.web.squad_routes import build_squad_routes

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Squads:
    """What the rest of the boot needs of the squads.

    Attributes:
        service: The squad service.
        command: The ``/squad`` and ``/proxy`` commands over it.
        routes: The web sidebar's routes.
        worktrees: The squads' worktrees, to start and close with the daemon.
        cleanup: Deletes finished sessions; to start and stop with the daemon.
        quiet: Tells a leader its quiet member, unless ``squads_quiet_minutes`` is
            0. To start and stop with the daemon.
        adder: Adds members; holds the member limit.
        sweep: Drops departed assignees and the Instructions.md folders of gone
            squads, for the boot checks.
        statuses: Each chat's status, for the sidebar.
        keeps_cards: Whether the owner took a thread out of auto mode.
    """

    service: SquadService
    command: SquadCommand
    routes: list[Route]
    worktrees: Worktrees
    cleanup: FinishedCleanup
    quiet: QuietNotices
    adder: SquadAdder
    sweep: Callable[[], Awaitable[None]]
    statuses: SessionStatuses
    keeps_cards: Callable[[str], Awaitable[bool]]


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    store: MessageStore,
    router: PeerRouter,
    pool: SubagentPool,
    outcomes: CardOutcomes,
    primary: str,
    model_aliases: Set[str],
    approvals: ApprovalBroker,
    root: Path,
    blocked: Sequence[Path],
    git: RepoGit,
    shells: ShellService,
    on_made: SessionMadeHook,
) -> Squads:
    """Build the squad service, attach it to the manager, and give agents the tools.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls and hears when it stops. The cards of a session
    with a proxy, and of the members it leads, show in the proxy's thread. A member
    with a worktree has its shell start there.

    Args:
        core: The core services; its manager, cards and dispatcher follow the
            squads, and its registry gets the ``squad``, ``group_chat``,
            ``squad_task`` and ``finish`` tools.
        config: Supplies the owner's handles and the member limit.
        factory: Opens the database the squads live in.
        store: The message store, which keeps the mail stop notices are sent as.
        router: Delivers chief's own messages to leaders, wakes a post's readers
            and sends the stop notices.
        pool: Lists each member's live subagents.
        outcomes: Lists each member's parked approval cards.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.
        approvals: The open approval cards, which the tool's cards join.
        root: The instance dir, which holds the worktrees.
        blocked: ``shell.blocked_paths`` dirs, where no squad's repo may be.
        git: Runs the squads' git in the shell's sandbox.
        shells: The agents' shells.
        on_made: Runs the session-made hooks for each session a squad creates.

    Returns:
        What the daemon runs and the rest of the boot uses.

    Raises:
        ValueError: If the core has no approval-card path; the tool's risky
            steps cannot be asked without it.
    """

    async def tell(channel: str, thread_key: str, text: str, sender: str) -> None:
        message = PeerMessage(new_id(), sender, thread_key, text)
        await router.deliver(message, channel, render(message, CHIEF))

    async def tell_as_owner(thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), OWNER, thread_key, text)
        rendered = render(message, "the owner")
        # The member's own channel: a chat with others runs its first turn there.
        channel = await core.manager.channel(thread_key) or WEB_CHANNEL
        await router.deliver(message, channel, rendered, OWNER)

    def alert(text: str) -> None:
        channel, thread = primary_target(config)
        router.wake_later(
            channel, thread, partial(core.dispatcher.keep_notice, text=text)
        )

    if core.ask is None:
        raise ValueError(
            "the squad tool needs the approval-card path, which is not wired"
        )
    # Every open page reloads its squads and chats on this: a write, or a session
    # made or deleted, changes what the sidebar shows.
    changed = partial(core.hub.broadcast, {"type": "squads"})

    def squads_moved() -> None:
        changed()
        statuses.squads_changed()

    squads = SquadStore(factory, squads_moved)
    statuses = build_statuses(
        core.manager,
        pool,
        approvals,
        squads,
        store,
        router.wake_limit,
        core.hub.broadcast,
    )

    def seen(thread_key: str, frame: dict[str, str]) -> None:
        # Only a squad's own sessions move its page; any other would flood every client.
        if thread_key in squads.inside:
            core.hub.broadcast(frame)

    def held(reader: str) -> None:
        # A refused wake leaves its leader's mail waiting: re-check its status and page.
        statuses.changed(reader)
        seen(reader, {"type": "activity", "thread": reader})

    router.wake_limit.set_on_held(held)

    def wake(channel: str, thread_key: str) -> None:
        router.wake_later(channel, thread_key, core.dispatcher.wake_owed)

    owner_only = partial(owner_audience, owner_handles=config.imessage_owner_handles)

    async def place(thread_key: str) -> Elsewhere | None:
        channel_of = core.manager.channel
        # A member reaches the owner through its leader, anyone else by itself.
        speaker, name, leader = thread_key, f"session {short_name(thread_key)}", None
        outside = False
        if leading := (await service.leaders()).get(thread_key):
            channel = await channel_of(leading)
            if channel is None:  # no session to show it in: keep it answerable
                return None
            speaker, name = leading, f"member {short_name(thread_key)}"
            leader = (channel, leading)
            # A member's own chat with others in it: its held calls are a stranger's.
            outside = not owner_only(await channel_of(thread_key) or "", thread_key)
        if proxy := await service.proxy_of(speaker):
            channel = await channel_of(proxy)
            # The owner's handles may have changed since the proxy was chosen.
            if channel is not None and owner_only(channel, proxy):
                return Elsewhere(channel, proxy, name, leader, outside)
        return Elsewhere(*leader, name, leader, outside) if leader else None

    async def tell_leader(leader: str, text: str) -> None:
        # A leader deleted along with its squad leaves the owner's chat to tell.
        thread = leader if await core.manager.channel(leader) else primary
        await tell(await core.manager.channel(thread) or "", thread, text, CHIEF)

    worktrees = Worktrees(
        squads,
        WorktreeStore(factory),
        git,
        root,
        (code_dir(), root, *blocked),
        tell_leader,
    )

    async def sweep() -> None:
        await tasks.sweep()
        sweep_instructions([squad.key for squad in await squads.all()])

    async def resync(squad_keys: set[str]) -> None:
        await core.cards.refresh()
        # Before the worktrees: git can be slow, and the leader's notice need not wait.
        await sweep()
        for key in squad_keys:
            await worktrees.sync(key)

    service = SquadService(
        squads,
        core.manager,
        owner_only,
        primary,
        model_aliases,
        tell,
        tell_as_owner,
        owner_notifier(core.dispatcher, primary_target(config)),
        resync,
        wake,
        worktrees,
        tool_sets=core.tool_sets,
        on_made=on_made,
    )
    core.manager.set_squads(service)
    shells.start_dir = service.worktree

    def open_cards(thread_key: str) -> list[Card]:
        # Parked cards wait for an outcome after they close; asked ones only while open.
        asked = [c for c in approvals.open_cards() if c.thread_key == thread_key]
        cards = {card.id: card for card in (*outcomes.waiting(thread_key), *asked)}
        return [cards[number] for number in sorted(cards)]

    def has_subagents(thread_key: str) -> bool:
        return bool(pool.live(thread_key, ending=True))

    def card_changed(key: str) -> None:
        seen(key, {"type": "squads"})
        statuses.cards_changed()

    core.cards.set_placer(place, tell, card_changed)
    stops = SquadStops(squads, core.manager, tell, wake, core.budget, alert)
    core.budget.set_on_squad_spend(stops.charged)
    timeout = config.hooks_timeout_seconds

    async def carded_less(thread_key: str) -> bool:
        return await covered(core.hooks.covers(), thread_key, timeout, logger)

    async def carded_by_choice(thread_key: str) -> bool:
        return await keeps_cards(core.hooks.keeps_cards(), thread_key, timeout, logger)

    async def send_one(sender: str, to: str, text: str) -> str:
        # A run takes a message only through send_msg, which has the owner's card.
        if problem := subagent_problem(to):
            return f"error: {problem}"
        return await router.send(sender, Recipients((to,)), text)

    adder = register_squad_tool(
        core.registry,
        service,
        core.manager,
        send=send_one,
        ask=core.ask,
        cards=core.cards,
        max_members=config.squads_max_members,
        at_limit=stops.at_limit,
        keeps_cards=carded_by_choice,
        covered=carded_less,
    )

    board = Board(BoardStore(factory, changed), service, router)
    register_group_chat_tool(core.registry, board)

    core.manager.set_on_wipe(lambda _: changed())
    core.manager.set_on_listing(changed)
    core.manager.set_on_activity(
        lambda key: seen(key, {"type": "activity", "thread": key})
    )
    tasks = TaskBoard(service, squads.tasks, router)
    register_squad_task_tool(core.registry, tasks)

    async def known(thread_key: str) -> bool:
        """Whether the sidebar has this chat; Main is there before it has a row."""
        return thread_key == "web:main" or (
            await core.manager.channel(thread_key) is not None
        )

    routes = [
        *build_squad_routes(
            service, model_aliases, approvals, carded_less, board, known
        ),
        *build_order_routes(
            SidebarOrder(factory),
            service,
            core.manager.set_pinned,
            known,
            core.hub.broadcast,
        ),
        *build_squad_page_routes(
            service, board, tasks, stops, core.manager, statuses, router, approvals
        ),
    ]

    async def tidy(thread_key: str) -> None:
        pool.cancel_children(thread_key)
        await core.cron.delete_waking(thread_key)
        await core.monitors.delete_waking(thread_key)

    unread = core.manager.has_unread_mail
    finishing = Finishing(service, squads, router, open_cards, unread, tidy)
    register_finish_tool(core.registry, finishing)
    stall = StallReminder(
        service,
        squads.tasks,
        router,
        core.manager,
        open_cards,
        has_subagents,
    )
    notices = StopNotices(
        squads, store, core.manager, router, pool, outcomes, open_cards, stall.idle
    )
    quiet = QuietNotices(
        squads,
        store,
        router,
        core.manager,
        open_cards,
        has_subagents,
        config.squads_quiet_minutes * 60,
    )

    async def on_stop(thread_key: str, text: str, failed: bool) -> None:
        await statuses.turn_stopped(thread_key, text, failed)
        with stall.stopping(thread_key):
            try:
                await notices.stopped(thread_key, text, failed)
            except Exception:
                logger.exception("could not send the stop notice of %s", thread_key)
        try:
            await notices.settled(thread_key)
        except Exception:
            logger.exception("could not settle the stop of %s's leader", thread_key)
        # After the notice, whose turn may leave nothing to remind the leader of.
        await stall.turn_ended(thread_key)

    async def owner_said(thread_key: str, text: str) -> None:
        if note := await service.owner_note(thread_key, text):
            await router.leave_note(note)

    core.dispatcher.set_on_stop(on_stop)
    core.dispatcher.set_on_owner_said(owner_said)
    core.dispatcher.set_on_start(statuses.turn_started)
    command = SquadCommand(service, carded_less, board, stops, tasks)
    tell_owner = partial(core.dispatcher.keep_notice, *primary_target(config))
    cleanup = FinishedCleanup(squads.finished, core.manager, tidy, tell_owner)
    return Squads(
        service,
        command,
        routes,
        worktrees,
        cleanup,
        quiet,
        adder,
        sweep,
        statuses,
        carded_by_choice,
    )
