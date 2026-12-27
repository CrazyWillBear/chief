"""Boot phase for squads: the service, attached to the manager, and ``/squad``."""

from functools import partial

from chief.approval_tools import CardOutcomes
from chief.boot.wiring import Core
from chief.card_surface import Elsewhere
from chief.config import Config
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.notices import StopNotices
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.text import short_name
from chief.subagents.pool import SubagentPool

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
) -> SquadCommand:
    """Build the squad service and make the session manager obey it.

    A member's approval cards show in its leader's thread from here on, and its
    leader hears when it stops.

    Args:
        core: The core services; its manager, cards and dispatcher follow the squads.
        config: Supplies the owner's handles.
        factory: Opens the database the squads live in.
        store: The message store, which keeps the mail stop notices are sent as.
        router: Delivers a new leader's first message and the stop notices.
        pool: Lists each member's live subagents.
        outcomes: Lists each member's parked approval cards.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.

    Returns:
        The ``/squad`` command over the service.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    squads = SquadStore(factory)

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
    core.cards.set_placer(place)
    return SquadCommand(service)
