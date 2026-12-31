"""Boot phase for messaging: the router and the subagent pool.

Wired into the manager (orphan cleanup) and the restart controller (restart
notices) — kept out of ``chief.boot.app`` so that file stays a short table of
contents.
"""

import asyncio
from functools import partial

from chief.agent.prompt import INSTRUCTIONS_PATH, read_owner_file
from chief.audit import AuditLog
from chief.boot.wiring import Core
from chief.config import Config
from chief.daemon import Peers
from chief.owner import primary_target
from chief.peers.loopguard import PairCounter
from chief.peers.pauses import Pauses
from chief.peers.router import PeerRouter
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import Provider
from chief.squads.text import as_argument, short_name
from chief.subagents.drive import RunDeps
from chief.subagents.notices import write_notices
from chief.subagents.pool import SubagentPool
from chief.subagents.slots import MEMBER_SUBAGENTS, MemberSlots


def build_peers(
    core: Core,
    config: Config,
    store: MessageStore,
    audit: AuditLog,
    provider: Provider,
) -> Peers:
    """Build the router and subagent pool and wire them into the core.

    The router wakes idle receivers through the real dispatcher; the pool gates
    each run through the parent's tools factory.

    Args:
        core: The core services to wire into; needs a ``tools_factory``.
        config: Daemon config.
        store: Resolves thread channels and holds sent messages.
        audit: Records peer messages.
        provider: Model provider subagents run on.

    Returns:
        The messaging services.

    Raises:
        ValueError: If ``core`` has no ``tools_factory``.
    """
    if core.tools_factory is None:
        raise ValueError("build_peers needs the core's tools_factory")
    counter = PairCounter(config.peers_loop_warn_count, config.peers_loop_window_s)

    async def paused(a: str, b: str) -> None:
        first, second = (as_argument(short_name(key)) for key in (a, b))
        text = (
            f"Paused {short_name(a)} and {short_name(b)}: they kept messaging each "
            "other for 10 rounds without doing anything else. Their messages are "
            f"kept. To let them go on: /session resume {first} {second}"
        )
        # Saved in the owner's primary thread, as a wake so the pause never waits.
        channel, thread = primary_target(config)
        router.wake_later(
            channel, thread, partial(core.dispatcher.keep_notice, text=text)
        )

    pauses = Pauses(paused)
    core.dispatcher.set_on_turn(pauses.record_turn)
    core.dispatcher.set_on_owner(pauses.owner_spoke)
    core.manager.set_on_wipe(pauses.forget)
    audience = partial(owner_audience, owner_handles=config.imessage_owner_handles)
    router = PeerRouter(
        core.manager,
        store,
        audit,
        core.dispatcher.wake_mail,
        counter,
        pauses,
        audience,
        config.squads_outside_wakes_per_hour,
    )
    deps = RunDeps(
        provider=provider,
        default_model=lambda: core.manager.default_model,
        slots=asyncio.Semaphore(config.subagents_max_concurrent),
        budget=core.budget,
        post_tool=core.post_tool,
        downgrade_model=config.models.get("downgrade"),
        member_slots=MemberSlots(
            config.squads_max_subagents, MEMBER_SUBAGENTS, core.manager.is_member
        ),
        stopped=core.manager.stopped,
        charged_to=core.manager.charged_to,
    )
    pool = SubagentPool(
        deps,
        core.tools_factory,
        router.deliver,
        audit,
        float(config.subagents_idle_timeout_s),
        partial(read_owner_file, INSTRUCTIONS_PATH),
    )
    router.pool = pool
    core.manager.set_on_wipe(pool.cancel_children)
    data_dir = config.db_path.parent

    def pre_restart() -> None:
        write_notices(data_dir, pool.snapshot_for_restart())

    core.restart.add_pre_restart(pre_restart)
    return Peers(router, pool, pre_restart)
