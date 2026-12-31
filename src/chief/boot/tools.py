"""Assemble chief's default native toolset onto a ToolRegistry.

One place wires every in-process tool the agent gets at boot: the
self-management tools (``session``/``switch_model``/``monitor``/``schedule``), the
file tools (``read_file``/``write_file``/``edit_file``), the host
``shell``, ``restart``, ``update``, skills, and subagent spawn. Package discovery
is the ``chief-pkg`` CLI run through ``shell`` and install is document-driven, so
neither is its own native tool. Channel- and capability-specific tools arrive later
as package-registered tools, and ``text_owner`` is registered in ``boot/app.py``,
beside the dispatcher it sends through; this is only the always-on core set.
"""

import contextlib
from collections.abc import Mapping, Sequence, Set
from functools import partial
from pathlib import Path

from chief.agent.manager import SessionManager
from chief.agent.model_tools import register_switch_model_tool
from chief.agent.session_tools import register_session_tools
from chief.agent.squad_link import SquadLink
from chief.agent.tool_sets import ToolSets
from chief.approval_tools import (
    CardOutcomes,
    register_approval_result_tool,
    register_withdraw_tool,
)
from chief.approvals import ApprovalBroker
from chief.audit import AuditLog
from chief.config import Config
from chief.config.load import SECRET_ENV_NAMES
from chief.cron.service import CronService
from chief.cron.tools import register_cron_tools
from chief.gate import AskApproval
from chief.home import code_dir
from chief.hooks.pretool import SessionMadeHook
from chief.install.update_tool import register_update_tool
from chief.monitors.service import MonitorService
from chief.monitors.tools import register_monitor_tools
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.peers.router import PeerRouter
from chief.peers.tools import register_send_msg_tool
from chief.persistence.session_files import INSTRUCTIONS_FILE, SETTINGS_FILE
from chief.policy import DEFAULT_CHANNEL_DEFAULTS, StreamPolicy
from chief.restart.controller import RestartController
from chief.restart.tool import register_restart_tool
from chief.skills import SkillLibrary, register_skill_tools
from chief.squads.worktrees import WORKTREES_DIR
from chief.subagents import AgentRegistry, register_spawn_tool
from chief.subagents.passable import PassableGroups
from chief.subagents.pool import SubagentPool
from chief.tools import ToolContext, ToolRegistry
from chief.tools.files import Confine, register_file_tools
from chief.tools.nofollow import real_path
from chief.tools.shell.network import (
    CORE_NETWORK_COMMANDS,
    CORE_NETWORK_ERRORS,
    NetworkRules,
)
from chief.tools.shell.sandbox import Sandbox, blocked_dirs, probe_sandbox
from chief.tools.shell.service import ShellService, register_shell_tool
from chief.tools.shell.walls import Walls


async def build_shell(
    config: Config,
    root: Path,
    read_only: Sequence[Path],
    sealed: Sequence[Path],
    private: Sequence[Path] = (),
) -> tuple[tuple[Path, ...], Sandbox, ShellService]:
    """Probe the shell sandbox and build the shell service on it.

    Args:
        config: Supplies the shell settings and the owner socket path.
        root: The instance dir; its ``secrets/`` is always hidden.
        read_only: What the shell may not change (``boot/walls.py``).
        sealed: Folders hidden from it like the blocked paths.
        private: What is hidden too from a chat that may not read the others.

    Returns:
        The blocked dirs (the file tools refuse them too), the sandbox, and
        the shell service spawning its argv.
    """
    # Only a folder that is there can be hidden, and ssh reads one made later.
    with contextlib.suppress(OSError):  # say, a home that can't be written
        Path("~/.ssh").expanduser().mkdir(mode=0o700, exist_ok=True)
    blocked = blocked_dirs(config.shell_blocked_paths, config.shell_unblocked_paths)
    # bwrap masks only a socket that exists when the argv is built, and the
    # adapter binds it later (App.start), so leave a placeholder to mask now.
    # Absolute, because bwrap reads a relative destination from /.
    socket = root / config.socket_path
    socket.parent.mkdir(parents=True, exist_ok=True)
    if socket.is_symlink():
        socket.unlink()
    socket.touch()
    # A squad repo's config can name programs, which the daemon's git there runs:
    # of the instance they get the worktrees. Made now, as only what is there shows.
    worktrees = real_path(root) / WORKTREES_DIR
    with contextlib.suppress(OSError):  # a dangling link is in the way, say
        worktrees.mkdir(exist_ok=True)
    sandbox = await probe_sandbox(
        root / "secrets",
        (*blocked, *sealed),
        sockets=(socket,),
        strip_env=SECRET_ENV_NAMES,
        enabled=config.shell_sandbox,
        read_only=read_only,
        instance=root,
        private=private,
        repo_walls=Walls(closed=root, shown=(worktrees,)),
    )
    service = ShellService(
        workspace_dir=str(root),
        timeout_seconds=config.shell_timeout_seconds,
        output_limit=config.shell_output_limit,
        argv=sandbox.argv,
        network_argv=sandbox.network_argv,
        own_argv=sandbox.own_argv,
        own_network_argv=sandbox.own_network_argv,
        internet_argv=sandbox.internet_argv,
        own_internet_argv=sandbox.own_internet_argv,
        guest_walls=sandbox.guest_walls,
    )
    return blocked, sandbox, service


def network_rules(config: Config) -> NetworkRules:
    """What marks a shell call as needing network: the core lists plus config's.

    Args:
        config: Supplies ``shell.network_commands`` and ``shell.network_errors``.

    Returns:
        The rules.
    """
    return NetworkRules(
        commands=(*CORE_NETWORK_COMMANDS, *config.shell_network_commands),
        errors=(*CORE_NETWORK_ERRORS, *config.shell_network_errors),
    )


async def _tell_tools_changed(
    router: PeerRouter, hearer: str, by: str, body: str
) -> None:
    """Leave a session the note that its tools changed, from the session that did it.

    The note is read at the session's next turn; it wakes nothing.
    """
    await router.leave_note(PeerMessage(new_id(), by, hearer, body))


def register_native_tools(
    registry: ToolRegistry,
    *,
    manager: SessionManager,
    monitor_service: MonitorService,
    cron_service: CronService,
    restart: RestartController,
    audit: AuditLog,
    skills: SkillLibrary,
    shell_service: ShellService,
    agents_dir: Path,
    root: Path,
    tool_sets: ToolSets,
    spawn_groups: PassableGroups,
    confine: Confine,
    channel_defaults: Mapping[str, StreamPolicy] = DEFAULT_CHANNEL_DEFAULTS,
    blocked: Sequence[Path] = (),
    sealed: Sequence[Path] = (),
    private: Sequence[Path] = (),
    model_aliases: Set[str] = frozenset(),
    ask: AskApproval | None = None,
    approvals: ApprovalBroker | None = None,
    outcomes: CardOutcomes | None = None,
    router: PeerRouter | None = None,
    pool: SubagentPool | None = None,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    network: NetworkRules | None = None,
    on_made: SessionMadeHook | None = None,
) -> None:
    """Register the always-on native tool set onto a registry at boot.

    Args:
        registry: The registry to add the tools to.
        manager: Session manager the session and model tools drive.
        monitor_service: Backs the ``monitor`` tool.
        cron_service: Backs the ``schedule`` tool.
        restart: Holds the deferred restart ``restart`` and ``update`` ask for.
        audit: Where ``restart`` records itself.
        skills: Library the skill tools load from.
        shell_service: Owns the host shells the ``shell`` tool drives.
        agents_dir: Seeds the subagent registry for ``spawn_agent``.
        root: Repo root the file tools resolve relative paths against.
        tool_sets: Answers which tools each session is offered.
        spawn_groups: The permission groups ``spawn_agent`` offers and checks.
        blocked: ``shell.blocked_paths`` dirs the file tools refuse too.
        sealed: Folders the file tools neither read nor write.
        private: What they keep from a chat that may not read the others.
        model_aliases: Configured ``provider_aliases`` keys that
            ``switch_model``, ``session`` and ``spawn_agent``'s ``model``
            validate against.
        ask: Approval-card path the ``schedule`` tool raises for command
            schedules and ``session`` for a hide-list change; without it,
            both are refused.
        approvals: Broker whose parked cards ``withdraw_approval`` closes.
        outcomes: With ``approvals``, backs ``approval_result``.
        router: Backs ``send_msg``; absent in unit wiring with no messaging.
        pool: Runs ``spawn_agent``'s subagents; absent in unit wiring with no
            messaging.
        owner_handles: Lets ``session list`` mark the owner's threads.
        primary: The thread a forward to the owner goes to, for
            ``session list``.
        network: Which ``shell`` calls to hold for a network grant; None holds
            none.
        on_made: Told which chat made each new one, for the packages' hooks.
        confine: Says which files a call's chat reaches.
        channel_defaults: What a partial ``session`` stream policy fills from.
    """
    register_session_tools(
        registry,
        manager,
        owner_handles=owner_handles,
        primary=primary,
        model_aliases=model_aliases,
        ask=ask,
        on_made=on_made,
        audit=audit,
        on_tools_changed=(
            None if router is None else partial(_tell_tools_changed, router)
        ),
        tool_sets=tool_sets,
        channel_defaults=channel_defaults,
    )
    register_switch_model_tool(registry, manager, model_aliases=model_aliases)

    def squads() -> SquadLink:
        return manager.squads  # attached after the tools are registered

    register_monitor_tools(registry, monitor_service, squads)
    register_cron_tools(registry, cron_service, ask=ask, squads=squads)

    register_file_tools(
        registry,
        root,
        blocked,
        sealed,
        confine=confine,
        kept=(SETTINGS_FILE, INSTRUCTIONS_FILE),
        private=private,
        reads_all=shell_service.reads_all,
    )
    register_shell_tool(registry, shell_service, network=network)
    register_restart_tool(registry, restart.request, audit)

    async def tell_chat(context: ToolContext, text: str, wake: bool) -> None:
        if router is not None:
            message = PeerMessage(new_id(), CHIEF, context.thread_key, text)
            await router.deliver(message, context.channel, text, wake=wake)

    register_update_tool(
        registry,
        repo_dir=code_dir(),
        restart=restart,
        tell=tell_chat,
    )
    register_skill_tools(registry, skills)
    if approvals is not None:
        register_withdraw_tool(registry, approvals)
        if outcomes is not None:
            register_approval_result_tool(registry, approvals, outcomes)
    if router is not None:
        register_send_msg_tool(registry, router)
    if pool is not None:
        register_spawn_tool(
            registry,
            AgentRegistry(agents_dir),
            pool,
            model_aliases=model_aliases,
            default_model=lambda: manager.default_model,
            groups=spawn_groups,
        )
