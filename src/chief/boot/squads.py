"""Boot phase for squads: the service, attached to the manager, and its surfaces."""

from functools import partial

from starlette.routing import Route

from chief.boot.wiring import Core
from chief.config import Config
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.web.squad_routes import build_squad_routes

_SENDER = "chief"


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    router: PeerRouter,
    primary: str,
    model_aliases: frozenset[str],
) -> tuple[SquadCommand, list[Route]]:
    """Build the squad service and make the session manager obey it.

    Args:
        core: The core services; its manager gets the service.
        config: Supplies the owner's handles.
        factory: Opens the database the squads live in.
        router: Delivers a new leader's first message.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.

    Returns:
        The ``/squad`` command over the service, and the web sidebar's routes.
    """

    async def tell(channel: str, thread_key: str, text: str) -> None:
        message = PeerMessage(new_id(), _SENDER, thread_key, text)
        await router.deliver(message, channel, render(message, _SENDER))

    # Every open page reloads its squads on this: a write, or a session deleted
    # under one, changes what the sidebar shows.
    changed = partial(core.hub.broadcast, {"type": "squads"})
    service = SquadService(
        SquadStore(factory, changed),
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
    )
    core.manager.set_squads(service)
    core.manager.set_on_wipe(lambda _: changed())
    return SquadCommand(service), build_squad_routes(service, model_aliases)
