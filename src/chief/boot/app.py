"""Application wiring: build the whole daemon from a Config.

styleguide: file-length — the one table of contents for boot; every phase that
could leave already has, and splitting the core trio would break its closure.

``build_app`` reads as a table of contents — each phase is a helper called in
order. Persistence, gate, and adapters live in ``chief.boot.wiring`` (MCP in
``chief.boot.mcp``); the default toolset in ``chief.boot.tools``; hook
assembly in ``chief.boot.hooks``; the agent-core closure trap stays here.
Tests boot exactly this wiring with only the provider swapped for the
deterministic fake (the one scripted fake CI allows, PRD #183).
"""

import asyncio
import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any, Literal

from chief.adapters.base import LEAD
from chief.adapters.imessage_send import run_imsg_subprocess
from chief.agent.chat_reply import register_reply_tool
from chief.agent.cross_chat_card import argument_refusal, moved_row
from chief.agent.first_setup import FirstSetup
from chief.agent.idle_compact import IdleCompactService
from chief.agent.inbox import mail_message
from chief.agent.manager import SessionManager
from chief.agent.prompt import boot_prompt
from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.suggest import SUGGEST, suggestion_refusal, suggestion_rule
from chief.agent.text_owner import (
    IMESSAGE_CHANNEL,
    TEXT_OWNER,
    only_text_owner,
    register_text_owner_tool,
)
from chief.agent.tool_names import FINISH, SEND_MSG, SQUAD_TASK
from chief.agent.tool_sets import ToolSets
from chief.agent.wipe_card import SCHEDULE_TOOL, session_wipe_rule
from chief.approval_tools import PENDING_NOTE
from chief.approvals_command import approvals_command
from chief.autocompact_command import AutocompactCommand
from chief.boot.chats import build_chats
from chief.boot.hooks import build_hooks
from chief.boot.mcp import build_mcp
from chief.boot.monitors import build_monitors
from chief.boot.peers import build_peers
from chief.boot.persistence import build_persistence
from chief.boot.reach import file_reach, write_rules
from chief.boot.reload import build_reload
from chief.boot.reload_settings import build_apply_settings
from chief.boot.squads import build_squads
from chief.boot.tools import build_shell, network_rules, register_native_tools
from chief.boot.walls import (
    core_rules,
    guest_private,
    guest_walls,
    prepare_hidden,
    prepare_read_only,
    private_paths,
)
from chief.boot.wiring import (
    Core,
    Gate,
    build_adapters,
    build_compactor,
    build_gate,
    build_provider,
)
from chief.budget import Budget
from chief.bus import EventBus
from chief.card_surface import CardSurface, card_pointer
from chief.chat_history import ChatHistory
from chief.chats.card import CHAT_SETUP
from chief.commands import CommandSet
from chief.config import Config
from chief.cron.service import CronService
from chief.cron.timing import parse_quiet_hours
from chief.cron.updates import ensure_update_schedule
from chief.daemon import App
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.ended_schedules import schedules_ended
from chief.gate import GatedTools, OwnerCard, OwnerRule
from chief.gate_surface import (
    approval_asker,
    approval_parker,
    channel_announcer,
    owner_notifier,
)
from chief.handover import desktop_closed, desktop_note
from chief.home import chief_home, code_dir
from chief.hooks.context import SessionFacts, SquadFacts, SquadSeat
from chief.hooks.posttool import tool_screener
from chief.hooks.pretool import made_session, tool_decider
from chief.hooks.scope import scope_reader
from chief.hub import ObserverHub
from chief.idle_commands import IdleCompactCommand
from chief.install.update_guard import switching
from chief.instance_git import InstanceHistory
from chief.instance_tools import register_rollback_tool, rollback_command
from chief.mcpclient.manager import McpVisibility
from chief.mcpclient.start_notice import StartNotices
from chief.missing_models import MissingModels
from chief.owner import WEB_MAIN, primary_target
from chief.peers.trust import (
    LEAD_CAPABLE_TOOLS,
    between_owner_threads,
    owner_send_rule,
    send_refusal,
    stores_as_lead,
)
from chief.permissions import Internet, Permissions
from chief.persistence.db import SessionFactory
from chief.persistence.models import Stored, WakeRow, stored_words
from chief.persistence.open_cards import OpenCardStore
from chief.persistence.private_files import MCP_START_NOTIFIED, SANDBOX_STATUS
from chief.persistence.session_dirs import sweep_orphans
from chief.persistence.session_files import SessionFiles
from chief.persistence.state_dir import state_dir
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.profile_renames import finish_renames, renames_file
from chief.provider.base import Provider, ToolCall
from chief.provider.model_names import ModelNames
from chief.recipients import REPLY
from chief.restart.controller import RestartController
from chief.restart.give_way import GiveWay
from chief.restart.inflight import InflightLog
from chief.session_command import SessionCommand
from chief.skills import SkillLibrary, SkillsPoller
from chief.squads.repo_git import RepoGit
from chief.squads.shared import in_shared_folder
from chief.strangers import StrangerLog
from chief.subagents import AgentRegistry, SpawnChecks, SubagentScope
from chief.subagents.passable import PassableGroups
from chief.subagents.suggest import AgentSuggestions
from chief.told import ToldNames
from chief.tools import OfferScope, ToolContext, ToolDispatcher, ToolRegistry
from chief.tools.files import Reach
from chief.tools.nofollow import real_path
from chief.tools.shell.notice import SandboxNotice
from chief.tools.shell.prompt import shell_prompt_line
from chief.tools.shell.service import ShellKey, ShellService
from chief.tools.shell.walls import Walls

logger = logging.getLogger(__name__)

__all__ = ["App", "build_app"]

# Tools that act without saying who asks: a cut-off member's subagent gets none.
_UNNAMED_CALLERS = frozenset({"session", "schedule", "monitor"})


def _first_card(*rules: OwnerRule) -> OwnerRule:
    """Ask each rule in turn, for the first card one names."""

    async def card(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        for rule in rules:
            if named := await rule(call, context):
                return named
        return None

    return card


async def _build_agent_core(
    config: Config,
    provider: Provider,
    store: MessageStore,
    factory: SessionFactory,
    gate: Gate,
    skills: SkillLibrary,
    shell_service: ShellService,
    history: InstanceHistory,
    closed: Sequence[Path],
    opt_in_servers: list[str],
    screened: list[str],
    model_names: ModelNames,
) -> Core:
    """Build the budget, bus, registry, manager/dispatcher trio, monitors and cron.

    ``closed`` is where a chat with other people never writes, and ``opt_in_servers``
    the MCP servers whose tools only a group that names them gives (live). ``screened``
    holds the tool globs the injection screen reads live.
    """
    # The trio stays in one scope so ``tools_factory``'s late binding of
    # ``dispatcher`` (created below it) resolves at call time; splitting them
    # would break the closure cycle.
    budget = Budget(factory, config.budget_cap_usd, config.budget_warn_ratio)
    bus = EventBus()
    hub = ObserverHub()
    registry = ToolRegistry()

    # ``manager``, ``cron`` and ``monitors`` are assigned below; these read them
    # per call.
    async def seat(thread_key: str) -> SquadSeat | None:
        return await manager.squads.seat(thread_key)

    async def stored_timer(tool: str, row_id: int) -> WakeRow | None:
        if tool == SCHEDULE_TOOL:
            return await cron.find(row_id)
        return await monitors.find(row_id)

    async def stored(call: ToolCall) -> Stored | None:
        row = await moved_row(stored_timer, call)
        return None if row is None else stored_words(row)

    async def instructions(thread_key: str, limit: int) -> list[dict[str, Any]]:
        rows = await store.read_mail(thread_key, LEAD, limit)
        return [mail_message(row) for row in rows]

    files = SessionFiles()
    hooks, classifier, screen = build_hooks(
        config,
        provider,
        budget,
        gate.audit,
        default_model=lambda: manager.default_model,
        own_model=lambda model: manager.defaults.configured(model),
        squads=SquadFacts(seat, instructions),
        sessions=SessionFacts(
            auto=files.auto,
            set_auto=files.set_auto,
            with_auto=files.with_auto,
            unusable=files.unusable,
        ),
        screened=screened,
    )
    tool_sets = ToolSets(
        files,
        config.tool_profiles,
        gate.policy.rules.mcp_servers,
        hooks.tool_lists,
        opt_in_servers,
        hooks.chat_tools,
    )

    audience = partial(owner_audience, owner_handles=config.imessage_owner_handles)
    # What a spawn may be given: the same live state as the chat's own offer.
    spawn_groups = PassableGroups(
        tool_sets,
        registry.specs,
        audience,
        lambda: manager.mcp,
        gate.policy.rules.mcp_servers,
    )
    primary = primary_target(config)

    def withheld(thread_key: str) -> frozenset[str]:
        # A subagent runs these without saying who asks, so what a cut-off
        # member may not see can't be held from its subagent.
        return _UNNAMED_CALLERS if manager.squads.cut_off(thread_key) else frozenset()

    spawn_checks = SpawnChecks(
        AgentRegistry(config.agents_dir),
        spawn_groups,
        lambda name: manager.defaults.check_name(name, model_names.aliases),
        withheld,
    )

    agent_suggestions = AgentSuggestions(
        AgentRegistry(config.agents_dir), tool_sets, lambda: manager.defaults
    )
    agent_suggestions.register(registry)

    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        # A card for a lead's message the judge stopped saves no rule: "always" is once.
        squads = manager.squads
        if await stores_as_lead(store, audience, squads, call, context) or (
            await squads.briefs_outside(context.thread_key, call)
        ):
            return "lead message"
        return None

    async def refusal(call: ToolCall, context: ToolContext) -> str | None:
        return (
            argument_refusal(call)
            or suggestion_refusal(call)
            or agent_suggestions.refusal(
                call, tell_known=audience(context.channel, context.thread_key)
            )
            or await beyond(call, context)
            or await send_refusal(store, manager.squads, call, context)
        )

    async def owner_send(
        call: ToolCall, context: ToolContext
    ) -> Literal["ask", "on"] | None:
        on = SEND_MSG in tool_sets.added(context.thread_key, "unasked")
        return await owner_send_rule(store, audience, call, context, on=on)

    async def outright(call: ToolCall, context: ToolContext) -> bool:
        # Its owner rule cards every suggestion but those Soul's "always" covers.
        if call.name == SUGGEST:
            return True
        cut_off = manager.squads.cut_off(context.thread_key)
        if not cut_off and in_shared_folder(await seat(context.thread_key), call):
            return True
        # A send_msg with the same words would need a card.
        if await manager.squads.briefs_outside(context.thread_key, call):
            return False
        rules = gate.policy.rules
        if rules.messages_owner(call) or call.name in LEAD_CAPABLE_TOOLS:
            return True
        if await between_owner_threads(store, audience, call, context):
            return True
        folder = await manager.squads.worktree(context.thread_key)
        return folder is not None and rules.writes_into(call, folder)

    def permissions(channel: str, thread_key: str) -> Permissions:
        return tool_sets.permissions(
            thread_key,
            other_people=not audience(channel, thread_key),
            cut_off=manager.squads.cut_off(thread_key),
        )

    def internet(channel: str, thread_key: str) -> Internet:
        # Without the walls a command reaches the network whatever is set.
        if not shell_service.offline:
            return "ask"
        return permissions(channel, thread_key).internet or "ask"

    closed_to_guests = partial(guest_private, config, Path.cwd())
    reach = file_reach(
        Path.cwd(),
        permissions,
        audience,
        lambda: manager.squads,
        closed,
        closed_to_guests,
    )
    beyond, outside = write_rules(reach, gate.policy.rules)

    pre_tool = tool_decider(hooks, config.hooks_timeout_seconds, logger)
    scope = scope_reader(hooks, config.hooks_timeout_seconds, logger)
    post_tool = tool_screener(hooks, config.hooks_timeout_seconds, logger)

    def tools_factory(
        thread_key: str,
        channel: str,
        subagent: str | None = None,
        granted: tuple[str, ...] = (),
    ) -> ToolDispatcher:
        # A subagent's calls are gated on its parent's thread, unannounced.
        context = ToolContext(thread_key, channel, subagent)
        announce = channel_announcer(dispatcher, audience)
        # A subagent takes its parent's offers too, then its own narrower filter.
        other_people = not audience(channel, thread_key)

        def says_who() -> bool:
            return not (subagent and withheld(thread_key))

        # What the owner approved on a spawn's card comes on top of the chat's.
        extra = frozenset(granted)

        def admitted(name: str) -> bool:
            return name in extra or tool_sets.admits(
                thread_key, name, other_people=other_people
            )

        offers = {
            **dict.fromkeys(_UNNAMED_CALLERS, says_who),
            FINISH: lambda: manager.squads.temporary(thread_key),
            SQUAD_TASK: lambda: manager.squads.in_squad(thread_key),
            GROUP_CHAT: lambda: not manager.squads.isolated(thread_key),
            TEXT_OWNER: lambda: only_text_owner(channel, thread_key, audience),
            REPLY: lambda: channel == IMESSAGE_CHANNEL and other_people,
            CHAT_SETUP: lambda: not subagent and not other_people,
        }

        def profiles() -> str:
            return manager.defaults.describe_profiles()

        def spawn_note(context: ToolContext = context) -> str:
            return f"{profiles()} {spawn_groups.describe(context)}"

        offered = OfferScope(
            registry,
            offers,
            admits=admitted,
            notes=(
                {}
                if subagent
                else {"spawn_agent": spawn_note, "squad": profiles, "session": profiles}
            ),
        )
        gated = GatedTools(
            registry=SubagentScope(offered) if subagent else offered,
            policy=gate.policy,
            audit=gate.audit,
            context=context,
            ask=ask,
            # cli cards still block: cli has no tapback or reply.
            park=park if channel in (WEB_CHANNEL, IMESSAGE_CHANNEL) else None,
            on_always=gate.allow_always,
            here=files,
            others=other_people,
            announce=announce if config.gate_announce and not subagent else None,
            pre_tool=pre_tool,
            post_tool=post_tool,
            scope=scope,
            outright=outright,
            refusal=refusal,
            owner_send=owner_send,
            owner_rule=_first_card(
                spawn_checks.card,
                session_wipe_rule(
                    manager,
                    stored_timer,
                    tool_sets,
                    lambda: [spec.name for spec in registry.specs()],
                ),
                suggestion_rule(manager, files, gate.policy),
                agent_suggestions.card,
            ),
            stored=stored,
            lead_rule=judged_lead,
            internet=partial(internet, channel, thread_key),
            outside=outside,
            reveal=lambda c, at: manager.squads.with_task_text(at.thread_key, c),
        )
        # A subagent's thread_key is its parent's, so it inherits the globs.
        globs = manager.mcp
        return McpVisibility(
            gated,
            opt_in=globs.opt_in,
            shown=partial(globs.shown, thread_key),
            registered=globs.registered,
            hidden=partial(globs.hidden, thread_key),
            named=partial(tool_sets.names_tool, thread_key, other_people=other_people),
            granted=extra,
        )

    restart = RestartController(notice_dir=state_dir(config.db_path))
    inflight = InflightLog(state_dir(config.db_path))
    manager = SessionManager(
        provider=provider,
        tools_factory=tools_factory,
        store=store,
        files=files,
        tool_sets=tool_sets,
        default_model=config.default_model,
        default_effort=config.default_effort,
        system_prompt=boot_prompt(shell_prompt_line() + PENDING_NOTE + desktop_note()),
        setup=FirstSetup(state_dir(config.db_path)),
        skills_reader=skills.prompt_lines,
        max_concurrent=config.max_concurrent_sessions,
        max_concurrent_members=config.squads_max_concurrent,
        budget=budget,
        downgrade_model=config.models.get("downgrade"),
        model_names=model_names,
        compactor=build_compactor(config, provider),
        restart_gate=restart,
        hooks=hooks,
        hooks_timeout_seconds=config.hooks_timeout_seconds,
        on_turn_end=history.commit_turn,
        audience=audience,
        phone=primary[1] if primary[0] == IMESSAGE_CHANNEL else None,
    )
    manager.set_profiles(*config.profiles(), config.profile_notices)

    async def reads_all_chats(thread_key: str) -> bool | None:
        channel = await manager.channel(thread_key)
        if channel is None:
            return None
        return permissions(channel, thread_key).chats == "all"

    async def walls_of(key: ShellKey) -> Walls | None:
        # A command's shell is its maker's, though that chat may be gone: its row
        # still names the channel and thread.
        row = None if key.schedule is None else await cron.find(key.schedule)
        if row is not None and audience(row.wake_channel, row.wake_thread):
            return None
        thread, found = key.thread, None
        channel = None if thread is None else await manager.channel(thread)
        if thread is not None and channel is not None:
            if key.schedule is None and audience(channel, thread):
                return None
            found = await reach(ToolContext(thread, channel))
        if found is None or not found.guests:
            # Nobody to ask: it sees no folder of any chat.
            private_now = await asyncio.to_thread(closed_to_guests)
            found = Reach(anywhere=False, guests=True, private=private_now)
        return await asyncio.to_thread(guest_walls, config, Path.cwd(), found)

    shell_service.reads_all = reads_all_chats
    shell_service.walls_of = walls_of
    shell_service.answer = ChatHistory(factory, reads_all_chats).answer
    dispatcher = Dispatcher(
        manager,
        bus=bus,
        hub=hub,
        approvals=gate.approvals,
        strangers=StrangerLog(factory),
        restart=restart,
        channel_defaults=config.stream_channel_defaults,
        audience=audience,
        inflight=inflight,
    )

    async def send_imessage(thread: str, text: str) -> None:
        await dispatcher.adapter(IMESSAGE_CHANNEL).send(thread, text)

    register_text_owner_tool(registry, audience, send_imessage)
    register_reply_tool(registry, audience, send_imessage, run_imsg_subprocess)
    pointer = card_pointer(dispatcher, primary)
    notify_owner = owner_notifier(dispatcher, primary)
    screen.outage.attach(notify_owner)
    dispatcher.set_owner_notice(notify_owner)
    cards = CardSurface(dispatcher, gate.approvals, audience, pointer)
    ask = approval_asker(cards)
    park = approval_parker(
        cards, gate.outcomes, dispatcher.deliver_outcome, restart.closing_card
    )
    monitors = build_monitors(
        config, factory, bus, dispatcher.handle, classifier, screen
    )
    manager.set_on_wipe(monitors.forget_wake)
    manager.set_on_delete(gate.approvals.drop)
    manager.set_on_delete(shell_service.forget_chat)
    # Again for a chat made anew: a command that was about to run when the old one
    # went may have started a shell since.
    manager.set_on_new(shell_service.forget_chat)

    async def record_owner_notice(text: str) -> bool:
        return await dispatcher.post_notice(*primary, text)

    async def run_scheduled(
        thread: str | None, schedule: int, command: str
    ) -> dict[str, Any]:
        with restart.outside_turn():
            return await shell_service.run(ShellKey(thread, schedule=schedule), command)

    cron = CronService(
        factory,
        dispatcher.handle,
        parse_quiet_hours(config.quiet_hours),
        run_command=run_scheduled,
        clear_session=manager.refresh,
        notify=record_owner_notice,
        on_delete=shell_service.forget_schedule,
    )
    idle = IdleCompactService(store, manager, config.compaction_idle_global_s)
    skills_poller = SkillsPoller(skills)
    return Core(
        budget,
        bus,
        hub,
        registry,
        restart,
        manager,
        dispatcher,
        monitors,
        cron,
        idle,
        skills_poller,
        hooks,
        cards,
        screen,
        tool_sets,
        spawn_checks,
        classifier,
        reach,
        post_tool,
        ask,
        tools_factory,
        inflight,
    )


async def build_app(config: Config, provider: Provider | None = None) -> App:
    """Assemble every core service into the daemon.

    Args:
        config: Settings the whole daemon is built from.
        provider: Overrides the provider built from ``config`` (tests).

    Returns:
        The wired application.
    """
    # The live alias table: the sampling policy writes a setting a provider
    # refused into it, and /effort reads it.
    alias_settings = dict(config.provider_aliases)
    provider = provider or build_provider(
        config, Path.cwd() / "config.yaml", alias_settings
    )
    engine, factory, store = await build_persistence(config)
    skills = SkillLibrary(config.skills_dir)
    # Built before the core: cron runs command schedules on these shells.
    root = Path.cwd()
    notices: list[str] = []
    read_only = prepare_read_only(config, root, notices)
    sealed = prepare_hidden(config, root)
    private = private_paths(config, root)
    blocked, sandbox, shell_service = await build_shell(
        config, root, read_only, sealed, private
    )
    offline = sandbox.problem is None
    mcp_servers: dict[str, str] = {}  # tool name -> server, filled by build_mcp's
    # Only a real boolean counts, as in mcpclient/config.py.
    opt_in_servers = [
        name
        for name, spec in config.mcp_servers.items()
        if isinstance(spec, dict) and spec.get("opt_in") is True
    ]
    rules = core_rules(
        config,
        root,
        read_only,
        blocked,
        shell_offline=offline,
        mcp_servers=mcp_servers,
    )
    open_cards = OpenCardStore(factory)
    gate = build_gate(config, rules, ledger=open_cards)
    # chief_home, not the cwd: history must never land in a code checkout.
    history = InstanceHistory(
        chief_home(), read_only, box=sandbox.git, hidden=(*blocked, *sealed)
    )
    await history.ensure()
    screened = list(config.typesafe_screen_tools)  # a reload changes it in place
    # Every name that has been an alias or a profile is kept, to tell a removed
    # one, and which chats have chosen a removed alias as written.
    state = state_dir(config.db_path)
    model_names = ModelNames(
        ToldNames(state / "model-aliases.json"),
        ToldNames(state / "models-as-written.json"),
        ToldNames(state / "model-profiles.json"),
    )
    model_names.update(config.provider_aliases)
    core = await _build_agent_core(
        config,
        provider,
        store,
        factory,
        gate,
        skills,
        shell_service,
        history,
        (root / "secrets", *blocked, *sealed),
        opt_in_servers,
        screened,
        model_names,
    )

    peers = build_peers(core, config, store, gate.audit, provider)
    core.manager.set_on_schedules_ended(
        partial(
            schedules_ended,
            cron=core.cron,
            audit=gate.audit,
            channel=core.manager.channel,
            leave_note=peers.router.leave_note,
        )
    )
    # Accepted by `/model` / `switch_model` — see chief.provider.model_names.
    model_aliases = model_names.aliases
    # Main is there from the first start, whatever the primary is.
    # A forward to the owner targets this row by its `(owner, primary)` tag,
    # and send_msg refuses an unknown thread — so it exists from boot. Created
    # through the manager so a new iMessage primary gets its style note seeded.
    primary = primary_target(config)
    await core.manager.create(WEB_MAIN, WEB_CHANNEL)
    await core.manager.create(primary[1], primary[0])
    # A crash between a row delete and its directory delete leaves an orphan.
    sweep_orphans({row["thread"] for row in await store.list_sessions()})
    # And one during a profile's rename leaves chats and agent files on its old name.
    await finish_renames(
        core.manager, renames_file(config.db_path), AgentRegistry(config.agents_dir)
    )
    made = made_session(core.hooks, config.hooks_timeout_seconds, logger)
    register_native_tools(
        core.registry,
        manager=core.manager,
        on_made=made,
        monitor_service=core.monitors,
        cron_service=core.cron,
        restart=core.restart,
        audit=gate.audit,
        skills=skills,
        shell_service=shell_service,
        root=root,
        tool_sets=core.tool_sets,
        spawn_checks=core.spawn_checks,
        confine=core.reach,
        channel_defaults=config.stream_channel_defaults,
        blocked=blocked,
        sealed=sealed,
        private=private,
        model_aliases=model_aliases,
        ask=core.ask,
        approvals=gate.approvals,
        outcomes=gate.outcomes,
        router=peers.router,
        pool=peers.pool,
        owner_handles=config.imessage_owner_handles,
        primary=primary,
        network=network_rules(config),
    )
    assert shell_service.reads_all is not None  # set with the core
    register_rollback_tool(core.registry, history, shell_service.reads_all)
    await ensure_update_schedule(core.cron, config)
    idle_command = IdleCompactCommand(
        core.idle, core.manager, store, config.compaction_idle_default_s
    )
    commands = CommandSet(
        core.manager,
        core.monitors,
        core.cron,
        store,
        skills=skills,
        model_aliases=model_aliases,
        pool=peers.pool,
        alias_settings=alias_settings,
        idle=idle_command,
    )
    commands.register("rollback", rollback_command(history, shell_service.reads_all))
    approvals = approvals_command(gate.approvals, gate.policy, core.dispatcher.tapped)
    commands.register("approvals", approvals)
    commands.register("autocompact", AutocompactCommand(core.manager).handle)
    squads = build_squads(
        core,
        config,
        factory,
        store,
        peers.router,
        peers.pool,
        gate.outcomes,
        primary[1],
        model_aliases,
        gate.approvals,
        root,
        blocked,
        RepoGit(sandbox.wrapper),
        shell_service,
        made,
    )
    chats = build_chats(core, config, squads, model_aliases, made)
    commands.register("squad", squads.command.handle)
    commands.register("proxy", squads.command.proxy)
    sessions = SessionCommand(
        core.manager,
        squads.service,
        core.dispatcher,
        model_aliases,
        peers.router.resume,
    )
    commands.register("session", sessions.handle)
    for package, name, handler in core.hooks.commands():
        commands.register_package(package, name, handler)
    core.dispatcher.set_commands(commands)
    mcp_manager, mcp_configs, broker = build_mcp(
        config, core, commands, gate.audit, mcp_servers, opt_in_servers
    )

    async def tell_owner(text: str) -> None:
        channel, thread = primary
        await core.dispatcher.adapter(channel).send(thread, text)

    missing = MissingModels(
        core.manager,
        core.dispatcher,
        ToldNames(state_dir(config.db_path) / "missing-model-told.json"),
        primary,
    )
    told_path = state_dir(config.db_path) / MCP_START_NOTIFIED
    start_notices = StartNotices(tell_owner, told_path, real_path(root))
    apply_settings, reschedule = build_apply_settings(
        config,
        core,
        peers,
        squads,
        chats,
        idle_command,
        shell_service,
        provider,
        alias_settings,
    )
    build_reload(
        config,
        core,
        gate,
        peers,
        commands,
        mcp_manager,
        mcp_configs,
        screened=screened,
        apply_settings=apply_settings,
        reschedule=reschedule,
        warn=start_notices.warn,
        provider=provider,
        missing=missing,
        root=root,
        read_only=read_only,
    )
    # The shells last: a turn cut short sees its command die, and must not get far.
    core.restart.add_closer(mcp_manager.stop)
    core.restart.add_closer(shell_service.aclose)
    adapters = build_adapters(
        config,
        core,
        store,
        commands,
        gate.approvals,
        broker,
        squads.service,
        squads.routes,
        squads.statuses,
        mcp_servers,
        peers.pool,
        gate.audit,
        sandbox.problem,
    )

    sandbox_notice = SandboxNotice(
        state_dir(config.db_path) / SANDBOX_STATUS, tell_owner
    )

    return App(
        config=config,
        engine=engine,
        store=store,
        manager=core.manager,
        dispatcher=core.dispatcher,
        sessions=sessions,
        socket_adapter=adapters.socket,
        monitor_service=core.monitors,
        cron_service=core.cron,
        idle_service=core.idle,
        skills_poller=core.skills_poller,
        decisions=DecisionRecords(root / DECISIONS_DIR),
        bus=core.bus,
        hub=core.hub,
        web_adapter=adapters.web_adapter,
        web_server=adapters.web_server,
        composer=adapters.composer,
        mcp_manager=mcp_manager,
        mcp_configs=mcp_configs,
        imessage_adapter=adapters.imessage,
        shell_service=shell_service,
        worktrees=squads.worktrees,
        cleanup=squads.cleanup,
        quiet=squads.quiet,
        statuses=squads.statuses,
        cards=core.cards,
        open_cards=open_cards,
        outage=core.screen.outage,
        peers=peers,
        history=history,
        inflight=core.inflight,
        give_way=(
            GiveWay(
                core.restart,
                core.inflight,
                Path.cwd(),
                partial(switching, code_dir()),
            )
            if desktop_closed() and core.inflight
            else None
        ),
        restart=core.restart,
        boot_checks=(
            lambda: sandbox_notice.check(sandbox.problem),
            *(partial(core.dispatcher.keep_notice, *primary, text) for text in notices),
            lambda: history.notify(tell_owner),
            lambda: start_notices.warn(mcp_configs),
            missing.tell_owner,
            squads.sweep,
        ),
    )
