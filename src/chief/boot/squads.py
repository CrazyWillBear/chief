"""Boot phase for squads: the service, its tool, ``/squad`` and the web routes."""

import logging
from functools import partial

from starlette.routing import Route

from chief.approval_tools import CardOutcomes
from chief.approvals import ApprovalBroker
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.hooks.pretool import covered
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.board import BoardStore
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.squads.board import Board
from chief.squads.board_tool import register_squad_post_tool
from chief.squads.command import SquadCommand
from chief.squads.notices import StopNotices
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.text import short_name
from chief.squads.tools import register_squad_tool
from chief.subagents.pool import SubagentPool
from chief.web.squad_routes import build_squad_routes

logger = logging.getLogger(__name__)

_SENDER = "chief"


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    store: MessageStore,
    router: PeerRouter,
    pool: SubagentPool,
    outcomes: CardOutcomes,
    primary: str,
    model_aliases: frozenset[str],
    approvals: ApprovalBroker,
) -> tuple[SquadCommand, list[Route]]:
    """Build the squad service, attach it to the manager, and give agents the tools.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls and hears when it stops.

    Args:
        core: The core services; its manager, cards and dispatcher follow the
            squads, and its registry gets the ``squad`` and ``squad_post`` tools.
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

    Returns:
        The ``/squad`` command over the service, and the web sidebar's routes.

    Raises:
        ValueError: If the core has no approval-card path; the tool's risky
            steps cannot be asked without it.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    if core.ask is None:
        raise ValueError(
            "the squad tool needs the approval-card path, which is not wired"
        )
    # Every open page reloads its squads on this: a write, or a session deleted
    # under one, changes what the sidebar shows.
    changed = partial(core.hub.broadcast, {"type": "squads"})
    squads = SquadStore(factory, changed)

    async def place(thread_key: str) -> Elsewhere | None:
        squad = squad_of(await squads.all(), thread_key)
        if squad is None or squad.leader == thread_key:
            return None
        channel = await core.manager.channel(squad.leader)
        if channel is None:  # no session to show it in: keep it answerable
            return None
        return Elsewhere(channel, squad.leader, short_name(thread_key))

    service = SquadService(
        squads,
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
        core.cards.refresh,
    )
    notices = StopNotices(squads, store, core.manager, router, pool, outcomes)
    core.dispatcher.set_on_stop(notices.stopped)
    core.manager.set_squads(service)
    core.cards.set_placer(place, tell)
    register_squad_tool(
        core.registry,
        service,
        core.manager,
        send=router.send,
        ask=core.ask,
        cards=core.cards,
        max_members=config.squads_max_members,
    )

    board = Board(BoardStore(factory), service, router)
    register_squad_post_tool(core.registry, board)

    async def carded_less(thread_key: str) -> bool:
        hooks, timeout = core.hooks.covers(), config.hooks_timeout_seconds
        return await covered(hooks, thread_key, timeout, logger)

    core.manager.set_on_wipe(lambda _: changed())
    routes = build_squad_routes(service, model_aliases)
    return SquadCommand(service, carded_less, board), routes
