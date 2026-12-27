"""Boot phase for squads: the service, its tool, and ``/squad``."""

import logging
from functools import partial

from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.hooks.pretool import covered
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.text import short_name
from chief.squads.tool import register_squad_tool

logger = logging.getLogger(__name__)

_SENDER = "chief"


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    router: PeerRouter,
    primary: str,
    model_aliases: frozenset[str],
) -> SquadCommand:
    """Build the squad service and make the session manager obey it.

    A member's approval cards show in its leader's thread from here on, and its
    leader is told of its held calls.

    Args:
        core: The core services; its manager and cards follow the squads, and its
            registry gets the ``squad`` tool.
        config: Supplies the owner's handles.
        factory: Opens the database the squads live in.
        router: Delivers chief's own messages to leaders.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.

    Returns:
        The ``/squad`` command over the service.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    store = SquadStore(factory)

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
    )
    core.manager.set_squads(service)
    core.cards.set_placer(place, tell)
    register_squad_tool(core.registry, service, core.cards)

    async def carded_less(thread_key: str) -> bool:
        hooks, timeout = core.hooks.covers(), config.hooks_timeout_seconds
        return await covered(hooks, thread_key, timeout, logger)

    return SquadCommand(service, carded_less)
