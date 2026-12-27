"""Boot phase for squads: the service, attached to the manager, and ``/squad``."""

from functools import partial

from chief.boot.wiring import Core
from chief.config import Config
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.stopping import SquadStops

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

    Args:
        core: The core services; its manager gets the service.
        config: Supplies the owner's handles.
        factory: Opens the database the squads live in.
        router: Delivers a leader's notices and wakes a resumed member.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.

    Returns:
        The ``/squad`` command over the service and the stops.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    store = SquadStore(factory)
    service = SquadService(
        store,
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
    )
    core.manager.set_squads(service)
    stops = SquadStops(
        store,
        core.manager,
        tell,
        lambda channel, thread_key: router.wake_later(
            channel, thread_key, core.dispatcher.wake_owed
        ),
    )
    return SquadCommand(service, stops)
