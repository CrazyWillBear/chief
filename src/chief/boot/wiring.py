"""Boot phases for ``build_app``: the infrastructure around the agent core.

Persistence, the gate/approval layer, and the channel adapters — each a small
helper so ``chief.boot.app.build_app`` reads as a table of contents. The agent core
(the manager/dispatcher/tools_factory closure trap) and the default toolset live
next door in ``chief.boot.app`` and ``chief.boot.tools``; MCP boot is in
``chief.boot.mcp``.
"""

import logging
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import yaml
from starlette.routing import Route

from chief.adapters.imessage import PROBLEM, IMessageAdapter
from chief.adapters.socket import SocketAdapter
from chief.agent.compaction import Compactor
from chief.agent.idle_compact import IdleCompactService
from chief.agent.manager import SessionManager
from chief.agent.tool_sets import ToolSets
from chief.agent.windows import WindowResolver
from chief.approval_tools import CardOutcomes
from chief.approvals import ApprovalBroker, CardLedger
from chief.audit import AUDIT_NAME, AuditLog
from chief.boot.monitors import contacts_roster, photo_stash
from chief.budget import Budget
from chief.bus import EventBus
from chief.card_surface import CardSurface
from chief.classifiers import Classifier
from chief.commands import CommandSet
from chief.config import Config, ConfigError, load_raw, merge_config
from chief.cron.service import CronService
from chief.dispatch import Dispatcher
from chief.gate import AskApproval
from chief.gate_cards import RuleNotSaved
from chief.gate_policy import GatePolicy
from chief.gate_rules import CoreRules
from chief.gate_store import APPROVED_NAME, load_approved
from chief.handover import STATE, desktop_closed
from chief.home import code_dir
from chief.hooks.posttool import PostTool
from chief.hooks.registry import HookRegistry
from chief.hub import ObserverHub
from chief.mcpclient.oauth import OAuthBroker
from chief.monitors.service import MonitorService
from chief.persistence.private_files import IMESSAGE_CURSOR
from chief.persistence.state_dir import state_dir
from chief.persistence.store import MessageStore
from chief.pkg import CLONED_PACKAGES_DIR
from chief.policy import owner_audience
from chief.profile_renames import renames_file
from chief.provider.base import Provider
from chief.provider.factory import build_provider as build_provider
from chief.registry_apply import INSTALLED_REGISTRY
from chief.restart.controller import RestartController
from chief.restart.inflight import InflightLog
from chief.screen import Screen
from chief.session_status import SessionStatuses
from chief.skills import SkillsPoller
from chief.squads.changes import HeldSquads
from chief.subagents import AgentRegistry, SpawnChecks
from chief.subagents.pool import SubagentPool
from chief.tools import ToolDispatcher, ToolRegistry
from chief.tools.files import Confine
from chief.web.accessibility import Accessibility
from chief.web.adapter import WebAdapter
from chief.web.agent_routes import build_agent_routes
from chief.web.app import build_web_app
from chief.web.auth import Auth, load_or_create_secret
from chief.web.chat_names import ChatNames
from chief.web.classifier_page import ClassifierPage
from chief.web.classifier_routes import build_classifier_routes
from chief.web.classifier_view import ClassifierView
from chief.web.composer import Composer
from chief.web.live import mark_chat_read
from chief.web.permission_group_routes import build_permission_group_routes
from chief.web.permission_groups import PermissionGroups
from chief.web.profile_routes import build_profile_routes
from chief.web.server import WebServer
from chief.web.settings_routes import build_settings_routes
from chief.web.settings_view import SettingsView

logger = logging.getLogger(__name__)


@dataclass
class Gate:
    """The gate/approval layer: audit trail, policy, its persister, broker."""

    audit: AuditLog
    policy: GatePolicy
    allow_always: Callable[[str], None]
    approvals: ApprovalBroker
    # What each closed card came to, for the ``approval_result`` tool.
    outcomes: CardOutcomes = field(default_factory=CardOutcomes)


@dataclass
class Core:
    """The agent core services build_app threads into the toolset and App."""

    budget: Budget
    bus: EventBus
    hub: ObserverHub
    registry: ToolRegistry
    restart: RestartController
    manager: SessionManager
    dispatcher: Dispatcher
    monitors: MonitorService
    cron: CronService
    idle: IdleCompactService
    # Keeps the shared skills index current; one loop for every session.
    skills_poller: SkillsPoller
    hooks: HookRegistry
    cards: CardSurface
    # The one injection screen, of tool results and monitor events.
    screen: Screen
    # Which tools each chat is offered; one instance, so a bad list is told once.
    tool_sets: ToolSets
    # What a spawn may be given; reads the same live state as tool_sets.
    spawn_checks: SpawnChecks
    # The one classifier: the settings page reads it and both that and a reload
    # change what answers.
    classifier: Classifier
    # Which files a call's chat reaches; the gate asks the same one.
    reach: Confine
    post_tool: PostTool | None = None
    ask: AskApproval | None = None
    # Builds a thread's gated tools; the subagent pool reuses it per run.
    tools_factory: Callable[..., ToolDispatcher] | None = None
    # Messages held unanswered, on disk; the boot resumes its leftovers.
    inflight: InflightLog | None = None


@dataclass
class Adapters:
    """The channel adapters registered on the dispatcher, plus the web server."""

    socket: SocketAdapter
    imessage: IMessageAdapter | None
    web_adapter: WebAdapter
    web_server: WebServer | None
    composer: Composer | None


def build_compactor(config: Config, provider: Provider) -> Compactor:
    """Build context compaction, sized to each thread's current model window.

    Args:
        config: Supplies the compaction and provider settings.
        provider: Runs the summarizing model turns.

    Returns:
        The compactor.
    """

    def budgeted(thread: str, channel: str) -> bool:
        return not owner_audience(channel, thread, config.imessage_owner_handles)

    return Compactor(
        provider,
        config.default_model,
        limit=config.compaction_limit,
        budgeted=budgeted,
        **compaction_settings(config),
    )


def compaction_settings(config: Config) -> dict[str, Any]:
    """Make what :meth:`~chief.agent.compaction.Compactor.configure` takes.

    Args:
        config: Supplies the compaction and provider settings.

    Returns:
        The keyword arguments.
    """
    resolver = WindowResolver(
        windows=config.compaction_windows,
        default_window=config.compaction_default_window,
        # An alias that only carries sampling settings for a default-backend
        # model (the sampling policy learns these) still sizes like that model.
        aliases=[
            name
            for name, alias in config.provider_aliases.items()
            if alias.renames(name)
        ],
        base_url=config.provider_base_url,
        api_key=config.openrouter_api_key,
    )
    return {
        "resolver": resolver,
        "ratio": config.compaction_ratio,
        "keep_chat": config.compaction_keep_chat,
        "keep_recent": config.compaction_keep_recent,
        "trim_tool_tokens": config.compaction_trim_tool_tokens,
        "note_max_tokens": config.compaction_note_max_tokens,
        "prompt_file": config.compaction_prompt_file,
        "message_budget": config.compaction_message_budget,
    }


def build_gate(
    config: Config,
    rules: CoreRules | None = None,
    config_path: Path = Path("config.yaml"),
    ledger: CardLedger | None = None,
) -> Gate:
    """Build the audit log, gate policy, always-allow persister, and broker.

    Args:
        config: Supplies the gate lists, tool scopes and the data directory.
        rules: Core's own rules for this box; None allows and floors nothing.
        config_path: Where an "always" rule is written, into ``gate.approved``.
        ledger: Where open cards are recorded across a restart; None keeps them in
            memory.

    Returns:
        The gate layer.
    """
    audit = AuditLog(config.db_path.parent / AUDIT_NAME)
    # Where "always" answers used to be saved; still read, never written.
    old_approved = load_approved(config.db_path.parent / APPROVED_NAME)
    policy = GatePolicy(
        never=frozenset(config.gate_never),
        approved=set(config.gate_approved) | old_approved,
        rules=rules or CoreRules(),
        always_scope=config.gate_always_scope,
    )

    def allow_always(rule: str) -> None:
        # Saved first: a rule that is not in the config is not applied either.
        try:
            _save_rule(rule, config_path)
        except (ConfigError, yaml.YAMLError, OSError) as error:
            logger.error("could not save %r to %s", rule, config_path, exc_info=True)
            raise RuleNotSaved(f"could not save to {config_path}") from error
        policy.allow_always(rule)

    return Gate(audit, policy, allow_always, ApprovalBroker(ledger=ledger))


def _save_rule(rule: str, path: Path) -> None:
    """Add one rule to config.yaml's ``gate.approved``, keeping what is there."""
    current = list((load_raw(path).get("gate") or {}).get("approved") or [])
    if rule not in current:
        merge_config({"gate": {"approved": [*current, rule]}}, path)


def build_classifier_settings(
    config: Config, core: Core, audit: AuditLog
) -> list[Route]:
    """The classifier settings page's routes, over the classifiers and config.yaml.

    Args:
        config: The boot config, which the page falls back to if config.yaml won't load.
        core: Supplies the classifier, the watches and the default model.
        audit: Records each change and the classifier runs the page shows.

    Returns:
        The page's routes.
    """
    view = ClassifierView(
        core.classifier,
        config,
        config.classifiers_dir,
        Path("config.yaml"),
        code_dir(),
        CLONED_PACKAGES_DIR,
        INSTALLED_REGISTRY,
        lambda: core.manager.default_model,
    )
    audience = partial(owner_audience, owner_handles=config.imessage_owner_handles)
    page = ClassifierPage(view, core.classifier, audit, audience)
    return build_classifier_routes(view, page, audit, core.monitors)


def build_adapters(
    config: Config,
    core: Core,
    store: MessageStore,
    commands: CommandSet,
    approvals: ApprovalBroker,
    broker: OAuthBroker,
    squads: HeldSquads,
    squad_routes: list[Route],
    statuses: SessionStatuses,
    tool_servers: Mapping[str, str],
    pool: SubagentPool,
    audit: AuditLog,
    shell_problem: str | None = None,
) -> Adapters:
    """Register the socket, darwin-gated iMessage and web adapters, and the web server.

    Args:
        config: Supplies the channel and web settings.
        core: The agent core; its dispatcher gets every adapter.
        store: Message store the web app reads.
        commands: Command set whose palette feeds the web UI.
        approvals: Broker the web UI answers cards through.
        broker: OAuth broker for the web UI's MCP logins.
        squads: The squads, which follow a renamed or deleted permission group.
        squad_routes: The web sidebar's squad routes.
        statuses: Each chat's status, for the sidebar.
        tool_servers: The MCP server each MCP tool belongs to, by tool name.
        pool: The running subagents.
        audit: The audit log the gate writes; the classifier page records there too.
        shell_problem: Why the shell is unsandboxed (None = sandboxed).

    Returns:
        The adapters; the web server exists only when a web password is set.
    """
    dispatcher = core.dispatcher
    socket_adapter = SocketAdapter(config.socket_path, dispatcher.handle)
    dispatcher.register(socket_adapter)

    imessage_adapter: IMessageAdapter | None = None
    # Of an earlier boot, maybe with iMessage still wanted; its adapter says it anew.
    (STATE / PROBLEM).unlink(missing_ok=True)
    if config.imessage_enabled and sys.platform == "darwin":
        imessage_adapter = IMessageAdapter(
            # fire_restart=False: adapter fires it after its cursor is durable.
            lambda m, t: dispatcher.handle(m, fire_restart=False, ticket=t),
            db_path=config.imessage_db_path,
            self_handles=config.imessage_self_handles,
            cursor_path=state_dir(config.db_path) / IMESSAGE_CURSOR,
            owner_db_path=config.imessage_owner_db_path,
            owner_handles=config.imessage_owner_handles,
            state=STATE,
            tell_owner=partial(dispatcher.post_notice, "web", "web:main"),
            poll_seconds=config.imessage_poll_seconds,
            restart=core.restart,
            # Poll stage, ahead of the FIFO worker: card answers, mid-turn owner texts.
            resolve_approval=dispatcher.resolve_approval,
            inject=dispatcher.try_inject,
            track=dispatcher.track,  # at enqueue: the cursor is already saved
            stash=photo_stash(config),  # the owner's photos, for a model to see
            closed=desktop_closed(),
            mark_read=partial(mark_chat_read, store, core.hub),
        )
        dispatcher.register(imessage_adapter)

    # Web-origin turns stream to the hub; other channels reach it as ticks.
    web_adapter = WebAdapter(core.hub)
    dispatcher.register(web_adapter)
    web_server: WebServer | None = None
    composer: Composer | None = None
    if config.web_password:
        audience = partial(owner_audience, owner_handles=config.imessage_owner_handles)

        def tool_names() -> list[str]:
            return [spec.name for spec in core.registry.specs()]

        # Messages is read only where iMessage is on; the owner's own db is optional.
        chat_dbs = [config.imessage_db_path, config.imessage_owner_db_path]
        chat_names = ChatNames(
            [db for db in chat_dbs if db] if config.imessage_enabled else [],
            contacts_roster(config),
        )
        composer = Composer(core.hub, core.manager, pool, approvals, commands.models)
        pool.set_on_update(composer.subagents_changed)
        core.cards.also_on_change(composer.subagents_changed)
        core.manager.set_on_busy(lambda _thread: composer.changed())
        core.manager.set_on_tuned(composer.changed)
        web_app = build_web_app(
            Auth(config.web_password, load_or_create_secret()),
            web_adapter,
            core.hub,
            dispatcher.handle,
            dispatcher.try_inject,
            dispatcher.send_now,
            dispatcher.routable,
            core.monitors,
            store,
            commands.palette,
            core.manager,
            approvals,
            config.stream_channel_defaults,
            config.imessage_owner_handles,
            statuses,
            broker,
            shell_problem,
            squad_routes,
            settings_routes=[
                *build_settings_routes(
                    core.manager,
                    core.tool_sets,
                    SettingsView(
                        core.manager,
                        core.tool_sets,
                        tool_names,
                        tool_servers,
                        audience,
                        walled=shell_problem is None,
                    ),
                    tool_names,
                    frozenset(config.provider_aliases),
                ),
                *build_profile_routes(
                    core.manager,
                    commands.models,
                    renames=renames_file(config.db_path),
                    agents=AgentRegistry(config.agents_dir),
                ),
                *build_agent_routes(
                    config.agents_dir,
                    lambda: (
                        list(core.manager.defaults.profiles),
                        core.manager.defaults.default,
                    ),
                    lambda: core.tool_sets.lists,
                ),
                *build_permission_group_routes(
                    PermissionGroups(
                        core.tool_sets,
                        core.manager.files,
                        AgentRegistry(config.agents_dir),
                        pool,
                        tool_names,
                        tool_servers,
                    ),
                    core.manager,
                    audience,
                    squads,
                ),
                *build_classifier_settings(config, core, audit),
            ],
            chat_names=chat_names,
            composer=composer,
            accessibility=Accessibility(
                state_dir(config.db_path) / "accessibility.json"
            ),
        )
        web_server = WebServer(web_app, config.web_host, config.web_port)
    return Adapters(socket_adapter, imessage_adapter, web_adapter, web_server, composer)
