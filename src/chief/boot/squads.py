"""Boot phase for squads: the service, its tool, ``/squad`` and the web routes."""

import logging
from functools import partial

from starlette.routing import Route

from chief.approvals import ApprovalBroker
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.hooks.pretool import covered
from chief.owner import primary_target
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.board import BoardStore
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.board import Board
from chief.squads.board_tool import register_squad_post_tool
from chief.squads.command import SquadCommand
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops
from chief.squads.text import CHIEF_SENDER, short_name
from chief.squads.tools import register_squad_tool
from chief.web.squad_routes import build_squad_routes

logger = logging.getLogger(__name__)


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    router: PeerRouter,
    primary: str,
    model_aliases: frozenset[str],
    approvals: ApprovalBroker,
) -> tuple[SquadService, SquadCommand, list[Route]]:
    """Build the squad service, attach it to the manager, and give agents the tools.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls.

    Args:
        core: The core services; its manager and cards follow the squads, and
            its registry gets the ``squad`` and ``squad_post`` tools.
        config: Supplies the owner's handles and the member limit.
        factory: Opens the database the squads live in.
        router: Delivers chief's own messages to leaders and wakes a post's readers.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.
        approvals: The open approval cards, which the tool's cards join.

    Returns:
        The squad service, the ``/squad`` command over it, and the web sidebar's
        routes.

    Raises:
        ValueError: If the core has no approval-card path; the tool's risky
            steps cannot be asked without it.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), CHIEF_SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, CHIEF_SENDER))

    async def announce(channel: str, thread_key: str, text: str) -> None:
        # A refused record still reaches the owner live; the notice is not kept.
        if not await core.dispatcher.post_notice(channel, thread_key, text):
            await core.dispatcher.send_notice(channel, thread_key, text)

    def alert(text: str) -> None:
        channel, thread = primary_target(config)
        router.wake_later(channel, thread, partial(announce, text=text))

    if core.ask is None:
        raise ValueError(
            "the squad tool needs the approval-card path, which is not wired"
        )
    # Every open page reloads its squads on this: a write, or a session deleted
    # under one, changes what the sidebar shows.
    changed = partial(core.hub.broadcast, {"type": "squads"})
    store = SquadStore(factory, changed)

    def wake(channel: str, thread_key: str) -> None:
        router.wake_later(channel, thread_key, core.dispatcher.wake_owed)

    async def place(thread_key: str) -> Elsewhere | None:
        squad = squad_of(await store.all(), thread_key)
        if squad is None or squad.leader == thread_key:
            return None
        channel = await core.manager.channel(squad.leader)
        if channel is None:  # no session to show it in: keep it answerable
            return None
        return Elsewhere(channel, squad.leader, short_name(thread_key))

    service = SquadService(
        store,
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
        core.cards.refresh,
        wake,
    )
    core.manager.set_squads(service)
    core.cards.set_placer(place, tell)
    stops = SquadStops(store, core.manager, tell, wake, core.budget, alert)
    core.budget.set_on_squad_spend(stops.charged)
    register_squad_tool(
        core.registry,
        service,
        core.manager,
        send=router.send,
        ask=core.ask,
        cards=core.cards,
        max_members=config.squads_max_members,
        at_limit=stops.at_limit,
    )

    board = Board(BoardStore(factory), service, router)
    register_squad_post_tool(core.registry, board)

    async def carded_less(thread_key: str) -> bool:
        hooks, timeout = core.hooks.covers(), config.hooks_timeout_seconds
        return await covered(hooks, thread_key, timeout, logger)

    core.manager.set_on_wipe(lambda _: changed())
    routes = build_squad_routes(service, model_aliases)
    command = SquadCommand(service, carded_less, board, stops)
    return service, command, routes
