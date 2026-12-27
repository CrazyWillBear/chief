"""Boot phase for squads: the service, its tool, ``/squad`` and the web routes."""

import logging
from collections.abc import Awaitable, Callable
from functools import partial

from starlette.routing import Route

from chief.approvals import ApprovalBroker
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.daemon import Peers
from chief.hooks.pretool import covered
from chief.peers.envelope import PeerMessage, new_id, render
from chief.persistence.board import BoardStore
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.board import Board
from chief.squads.board_tool import register_squad_post_tool
from chief.squads.command import SquadCommand
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.stall import StallReminder
from chief.squads.task_tool import register_squad_task_tool
from chief.squads.tasks import TaskBoard
from chief.squads.text import CHIEF, short_name
from chief.squads.tools import register_squad_tool
from chief.web.squad_routes import build_squad_routes

logger = logging.getLogger(__name__)


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    peers: Peers,
    primary: str,
    model_aliases: frozenset[str],
    approvals: ApprovalBroker,
) -> tuple[SquadCommand, list[Route], Callable[[], Awaitable[None]]]:
    """Build the squad service, attach it to the manager, and give agents the tools.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls.

    Args:
        core: The core services; its manager and cards follow the squads, and
            its registry gets the ``squad``, ``squad_post`` and ``squad_task`` tools.
        config: Supplies the owner's handles and the member limit.
        factory: Opens the database the squads live in.
        peers: Delivers chief's own messages and wakes a post's readers; its pool
            says which sessions have subagents running.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.
        approvals: The open approval cards, which the tool's cards join.

    Returns:
        The ``/squad`` command over the service, the web sidebar's routes, and the
        sweep that drops departed assignees, for the boot checks.

    Raises:
        ValueError: If the core has no approval-card path; the tool's risky
            steps cannot be asked without it.
    """
    router = peers.router

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), CHIEF, thread_key, text)
        await router.deliver(message, channel, render(message, CHIEF))

    if core.ask is None:
        raise ValueError(
            "the squad tool needs the approval-card path, which is not wired"
        )
    # Every open page reloads its squads on this: a write, or a session deleted
    # under one, changes what the sidebar shows.
    changed = partial(core.hub.broadcast, {"type": "squads"})
    store = SquadStore(factory, changed)

    async def place(thread_key: str) -> Elsewhere | None:
        squad = squad_of(await store.all(), thread_key)
        if squad is None or squad.leader == thread_key:
            return None
        channel = await core.manager.channel(squad.leader)
        if channel is None:  # no session to show it in: keep it answerable
            return None
        return Elsewhere(channel, squad.leader, short_name(thread_key))

    async def after_change() -> None:
        await core.cards.refresh()
        await tasks.sweep()

    service = SquadService(
        store,
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
        after_change,
    )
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
    tasks = TaskBoard(service, store.tasks, router)
    register_squad_task_tool(core.registry, tasks)
    stall = StallReminder(
        service,
        store.tasks,
        router,
        core.manager,
        approvals,
        lambda key: bool(peers.pool.live(key)),
    )
    core.manager.add_on_turn_end(stall.turn_ended)
    return SquadCommand(service, carded_less, board, tasks), routes, tasks.sweep
