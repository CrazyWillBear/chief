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
from chief.gate_surface import owner_notifier
from chief.home import code_dir
from chief.install.update_guard import switching
from chief.owner import primary_target
from chief.peers.loopguard import PairCounter
from chief.peers.pauses import Pauses
from chief.peers.router import PeerRouter
from chief.persistence.state_dir import state_dir
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import Provider
from chief.restart.tool import config_error
from chief.squads.text import as_argument, short_name
from chief.startcheck import check_startable
from chief.subagents.drive import RunDeps
from chief.subagents.notices import write_notices
from chief.subagents.pool import SubagentPool
from chief.subagents.run import describe_all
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
    member_slots = MemberSlots(
        config.squads_max_subagents, MEMBER_SUBAGENTS, core.manager.is_member
    )
    deps = RunDeps(
        provider=provider,
        default_model=lambda: core.manager.default_model,
        slots=asyncio.Semaphore(config.subagents_max_concurrent),
        budget=core.budget,
        post_tool=core.post_tool,
        downgrade_model=core.manager.defaults.over_budget_model,
        own_model=core.manager.defaults.subagent_model,
        member_slots=member_slots,
        stopped=core.manager.stopped,
        charged_to=core.manager.charged_to,
        default_effort=core.manager.defaults.inherited_effort,
        compactor=core.manager.compactor,
        own_limit=lambda named: core.manager.defaults.limit_of(named, None),
    )
    pool = SubagentPool(
        deps,
        core.tools_factory,
        router.deliver,
        audit,
        float(config.subagents_idle_timeout_s),
        partial(read_owner_file, INSTRUCTIONS_PATH),
        restarting=core.restart.holds_spawns,
    )
    router.pool = pool
    core.spawn_checks.runs = pool.get
    core.manager.set_on_wipe(pool.cancel_children)

    async def owner_said(thread_key: str, text: str) -> None:
        pool.forget_ended(thread_key)

    core.dispatcher.set_on_owner_said(owner_said)

    def agent_name(run_id: str) -> str:
        run = pool.get(run_id)
        return run.agent.name if run else ""

    core.cards.set_subagent_names(agent_name)
    # A run has a card open when it made the call, or the call sends it a message.
    pool.set_asking(
        lambda: {
            run_id
            for card in core.cards.approvals.open_cards()
            for run_id in (card.subagent, card.addressee)
        }
    )
    # A card answered can put its run over the list's cap.
    core.cards.also_on_change(pool.trim)
    data_dir = state_dir(config.db_path)

    def pre_restart() -> None:
        write_notices(data_dir, pool.snapshot_for_restart())

    def running() -> str:
        runs = pool.live(ending=True)
        return describe_all(runs) if runs else ""

    notify_owner = owner_notifier(core.dispatcher, primary_target(config))

    told: str | None = None  # the config error the owner was last told of

    async def ready(asked: bool) -> bool:
        # A restart may wait a long while, so the config is checked again first.
        nonlocal told
        error = await config_error(check_startable)
        if error is None:
            told = None
            return True
        # A restart the owner asked for is always reported; a handover that asks
        # again on every tick is reported once per error.
        if asked or error != told:
            await notify_owner(
                f"Not restarted: chief couldn't start from config.yaml ({error}). "
                "Fix it, then restart."
            )
        told = error
        return False

    core.restart.set_subagent_wait(
        running,
        float(config.subagents_restart_wait_s),
        answering=lambda: core.inflight is not None and core.inflight.answering(),
        updating=partial(switching, code_dir()),
        ready=ready,
    )
    core.restart.add_pre_restart(pre_restart)
    return Peers(router, pool, counter, member_slots, pre_restart)
