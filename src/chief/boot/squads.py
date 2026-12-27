"""Boot phase for squads: the service, attached to the manager, and ``/squad``."""

from functools import partial

from chief.approvals import ApprovalBroker
from chief.boot.wiring import Core
from chief.config import Config
from chief.peers.envelope import PeerMessage, new_id, render
from chief.peers.router import PeerRouter
from chief.persistence.db import SessionFactory
from chief.persistence.squads import SquadStore
from chief.policy import owner_audience
from chief.squads.command import SquadCommand
from chief.squads.service import SquadService
from chief.squads.tools import register_squad_tool

_SENDER = "chief"


def build_squads(
    core: Core,
    config: Config,
    factory: SessionFactory,
    router: PeerRouter,
    primary: str,
    model_aliases: frozenset[str],
    approvals: ApprovalBroker,
) -> SquadCommand:
    """Build the squad service, attach it to the manager, and give agents the tool.

    Args:
        core: The core services; its manager gets the service and its registry
            the ``squad`` tool.
        config: Supplies the owner's handles and the member limit.
        factory: Opens the database the squads live in.
        router: Delivers a new leader's first message.
        primary: The owner's primary thread.
        model_aliases: Model aliases a created session may use.
        approvals: The open approval cards, which the tool's cards join.

    Returns:
        The ``/squad`` command over the service.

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
    service = SquadService(
        SquadStore(factory),
        core.manager,
        partial(owner_audience, owner_handles=config.imessage_owner_handles),
        primary,
        model_aliases,
        tell,
    )
    core.manager.set_squads(service)
    register_squad_tool(
        core.registry,
        service,
        core.manager,
        send=router.send,
        ask=core.ask,
        approvals=approvals,
        max_members=config.squads_max_members,
    )
    return SquadCommand(service)
