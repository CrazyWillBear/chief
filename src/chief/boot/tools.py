"""Assemble chief's default native toolset onto a ToolRegistry.

One place wires every in-process tool the agent gets at boot: the
self-management tools (``session``/``switch_model``/``end_turn_silent``/
``monitor``/``schedule``), the
file tools (``read_file``/``write_file``/``edit_file``), the host
``shell``, ``restart``, skills, and subagent spawn. Package discovery
is the ``chief-pkg`` CLI run through ``shell`` and install is document-driven, so
neither is its own native tool. Channel- and capability-specific tools arrive later
as package-registered tools; this is only the always-on core set.
"""

import logging
from collections.abc import Callable, Sequence
from pathlib import Path

from chief.agent.manager import SessionManager
from chief.agent.model_tools import register_switch_model_tool
from chief.agent.prompt import INSTRUCTIONS_PATH, SYSTEM_PROMPT_PATH
from chief.agent.session_tools import register_session_tools
from chief.agent.silent_tool import register_end_turn_silent_tool
from chief.approval_tools import register_withdraw_tool
from chief.approvals import ApprovalBroker
from chief.audit import AuditLog
from chief.config import Config
from chief.config.load import SECRET_ENV_NAMES
from chief.config_history import HISTORY_DIR
from chief.contacts import CONTACTS_NAME
from chief.cron.service import CronService
from chief.cron.tools import register_cron_tools
from chief.gate import AskApproval
from chief.gate_rules import CoreRules
from chief.gate_store import APPROVED_NAME, save_approved
from chief.home import code_dir
from chief.instance_git import git_walls
from chief.monitors.service import MonitorService
from chief.monitors.tools import register_monitor_tools
from chief.peers.router import PeerRouter
from chief.peers.tools import register_send_msg_tool
from chief.pkg import CLONED_PACKAGES_DIR
from chief.policy import normalize_handle
from chief.restart.notice import RestartNotice
from chief.restart.tool import register_restart_tool
from chief.skills import SkillLibrary, register_skill_tools
from chief.subagents import AgentRegistry, register_spawn_tool
from chief.subagents.pool import SubagentPool
from chief.tools import ToolRegistry
from chief.tools.files import register_file_tools
from chief.tools.shell.sandbox import Sandbox, blocked_dirs, probe_sandbox
from chief.tools.shell.service import ShellGuard, ShellService, register_shell_tool

logger = logging.getLogger("chief.boot.tools")


def prepare_read_only(config: Config, root: Path) -> tuple[Path, ...]:
    """List what the sandboxed shell may not change, creating what is missing.

    Args:
        config: Supplies the classifiers, packages and data dirs.
        root: The instance dir.

    Returns:
        The code dir, config.yaml, the classifiers, the package dirs, the
        "always allow" file, the config history's dir and the instance's git
        config, hooks and info, each one existing.
    """
    # A path that doesn't exist can't be walled off, and the shell could then
    # create it itself, so these are made before the first shell starts.
    directories = (
        root / config.classifiers_dir,
        root / CLONED_PACKAGES_DIR,
        root / "packages",
        # The owner copies config.yaml back from what this holds.
        root / config.db_path.parent / HISTORY_DIR,
    )
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    approved = root / config.db_path.parent / APPROVED_NAME
    if not approved.exists():
        save_approved(set(), approved)
    paths = [code_dir(), *directories, approved, *git_walls(root)]
    if (packages := root / config.packages_dir).exists():
        paths.append(packages)
    config_path = root / "config.yaml"
    if config_path.exists():
        paths.append(config_path)
    else:
        logger.warning("%s is missing; the shell can create it", config_path)
    return tuple(paths)


async def build_shell(
    config: Config, root: Path, read_only: tuple[Path, ...]
) -> tuple[tuple[Path, ...], Sandbox, ShellService]:
    """Probe the shell sandbox and build the shell service on it.

    Args:
        config: Supplies the shell settings and the owner socket path.
        root: The instance dir; its ``secrets/`` is always hidden.
        read_only: What the shell may not change (:func:`prepare_read_only`).

    Returns:
        The blocked dirs (the file tools refuse them too), the sandbox, and
        the shell service spawning its argv.
    """
    blocked = blocked_dirs(config.shell_blocked_paths)
    sandbox = await probe_sandbox(
        root / "secrets",
        blocked,
        sockets=(config.socket_path,),
        strip_env=SECRET_ENV_NAMES,
        enabled=config.shell_sandbox,
        read_only=read_only,
    )
    service = ShellService(
        workspace_dir=str(root),
        timeout_seconds=config.shell_timeout_seconds,
        output_limit=config.shell_output_limit,
        argv=sandbox.argv,
    )
    return blocked, sandbox, service


def core_rules(
    config: Config,
    root: Path,
    read_only: tuple[Path, ...],
    blocked: Sequence[Path],
    *,
    shell_offline: bool,
) -> CoreRules:
    """Build the gate's core rules for this box.

    Args:
        config: Supplies ``gate.always_ask``, the owner handles and packages dir.
        root: The instance dir.
        read_only: The shell's read-only paths; writing one is owner-only too.
        blocked: ``shell.blocked_paths`` dirs.
        shell_offline: Whether the shell is sandboxed off the network.

    Returns:
        The rules.
    """
    return CoreRules(
        instance=root,
        # config.yaml and packages_dir even when missing at boot.
        floor_paths=(*read_only, root / "config.yaml", root / config.packages_dir),
        # Memory, skills, prompts and contacts; schedules, sessions and
        # monitors have their own tools. Anything else in the instance is judged.
        housekeeping=(
            root / config.skills_dir,
            root / config.agents_dir,
            root / INSTRUCTIONS_PATH.parent,
            root / SYSTEM_PROMPT_PATH,
            root / config.db_path.parent / CONTACTS_NAME,
        ),
        private=(root / "secrets", *blocked, root / ".git"),
        always_ask=frozenset(config.gate_always_ask),
        owner_handles=frozenset(
            normalize_handle(h) for h in config.imessage_owner_handles if h.strip()
        ),
        shell_offline=shell_offline,
    )


def register_native_tools(
    registry: ToolRegistry,
    *,
    manager: SessionManager,
    monitor_service: MonitorService,
    cron_service: CronService,
    restart_request: Callable[[RestartNotice | None], None],
    audit: AuditLog,
    skills: SkillLibrary,
    shell_service: ShellService,
    agents_dir: Path,
    root: Path,
    shell_guards: Sequence[ShellGuard] = (),
    blocked: Sequence[Path] = (),
    model_aliases: frozenset[str] = frozenset(),
    ask: AskApproval | None = None,
    approvals: ApprovalBroker | None = None,
    router: PeerRouter | None = None,
    pool: SubagentPool | None = None,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
) -> None:
    """Register the always-on native tool set onto a registry at boot.

    Args:
        registry: The registry to add the tools to.
        manager: Session manager the session and model tools drive.
        monitor_service: Backs the ``monitor`` tool.
        cron_service: Backs the ``schedule`` tool.
        restart_request: Asks for the deferred restart the ``restart`` tool wants.
        audit: Where ``restart`` records itself.
        skills: Library the skill tools load from.
        shell_service: Owns the host shells the ``shell`` tool drives.
        agents_dir: Seeds the subagent registry for ``spawn_agent``.
        root: Repo root the file tools resolve relative paths against.
        blocked: ``shell.blocked_paths`` dirs the file tools refuse too.
        shell_guards: Guards the ``shell`` tool consults.
        model_aliases: Configured ``provider_aliases`` keys that
            ``switch_model`` and ``session`` create validate against.
        ask: Approval-card path the ``schedule`` tool raises for command
            schedules and ``session`` for a hide-list change; without it,
            both are refused.
        approvals: Broker whose parked cards ``withdraw_approval`` closes.
        router: Backs ``send_msg``; absent in unit wiring with no messaging.
        pool: Runs ``spawn_agent``'s subagents; absent in unit wiring with no
            messaging.
        owner_handles: Lets ``session list`` mark the owner's threads.
        primary: The thread a forward to the owner goes to, for
            ``session list``.
    """
    register_session_tools(
        registry,
        manager,
        owner_handles=owner_handles,
        primary=primary,
        model_aliases=model_aliases,
        ask=ask,
    )
    register_switch_model_tool(registry, manager, model_aliases=model_aliases)
    register_end_turn_silent_tool(registry)
    register_monitor_tools(registry, monitor_service)
    register_cron_tools(registry, cron_service, ask=ask)
    register_file_tools(registry, root, blocked)
    register_shell_tool(registry, shell_service, guards=shell_guards)
    register_restart_tool(registry, restart_request, audit)
    register_skill_tools(registry, skills)
    if approvals is not None:
        register_withdraw_tool(registry, approvals)
    if router is not None:
        register_send_msg_tool(registry, router)
    if pool is not None:
        register_spawn_tool(registry, AgentRegistry(agents_dir), pool)
