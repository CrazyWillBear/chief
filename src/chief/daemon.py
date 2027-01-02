"""The assembled daemon and its lifecycle (built by chief.boot.app.build_app)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.imessage import IMessageAdapter
from chief.adapters.socket import SocketAdapter
from chief.agent.idle_compact import IdleCompactService
from chief.agent.manager import SessionManager
from chief.bus import EventBus
from chief.card_surface import CardSurface
from chief.config import Config
from chief.cron.service import CronService
from chief.decision_records import DecisionRecords
from chief.dispatch import Dispatcher
from chief.hub import ObserverHub
from chief.instance_git import InstanceHistory
from chief.mcpclient.manager import McpManager, ServerConfig
from chief.monitors.service import MonitorService
from chief.peers.loopguard import PairCounter
from chief.peers.router import PeerRouter
from chief.persistence.open_cards import OpenCardStore
from chief.persistence.store import MessageStore
from chief.restart.controller import RestartController
from chief.restart.give_way import GiveWay
from chief.restart.inflight import InflightLog
from chief.screen_outage import ScreenOutage
from chief.session_command import SessionCommand
from chief.session_status import SessionStatuses
from chief.skills import SkillsPoller
from chief.squads.cleanup import FinishedCleanup
from chief.squads.notices import QuietNotices
from chief.squads.worktrees import Worktrees
from chief.subagents.pool import SubagentPool
from chief.subagents.slots import MemberSlots
from chief.tools.shell.service import ShellService
from chief.web.adapter import WebAdapter
from chief.web.composer import Composer
from chief.web.server import WebServer

logger = logging.getLogger(__name__)


@dataclass
class Peers:
    """The messaging services ``build_app`` threads into tools and the App.

    ``pre_restart`` records the live subagents so each parent hears, after the
    reboot, that its subagent died (registered on the restart controller).
    """

    router: PeerRouter
    pool: SubagentPool
    counter: PairCounter
    member_slots: MemberSlots
    pre_restart: Callable[[], None]

    async def aclose(self) -> None:
        """Silently cancel subagents, then in-flight deliveries, at shutdown."""
        await self.pool.aclose()
        await self.router.aclose()


@dataclass
class App:
    """The assembled daemon and its lifecycle."""

    config: Config
    engine: AsyncEngine
    store: MessageStore
    manager: SessionManager
    dispatcher: Dispatcher
    socket_adapter: SocketAdapter
    monitor_service: MonitorService
    cron_service: CronService
    idle_service: IdleCompactService
    skills_poller: SkillsPoller
    #: Deletes auto mode's week-old records, whether or not it is on or installed.
    decisions: DecisionRecords
    bus: EventBus
    hub: ObserverHub
    web_adapter: WebAdapter
    web_server: WebServer | None
    mcp_manager: McpManager
    mcp_configs: tuple[ServerConfig, ...]
    imessage_adapter: IMessageAdapter | None
    shell_service: ShellService
    sessions: SessionCommand
    worktrees: Worktrees
    cleanup: FinishedCleanup
    quiet: QuietNotices
    statuses: SessionStatuses
    cards: CardSurface
    open_cards: OpenCardStore
    outage: ScreenOutage
    peers: Peers | None = None
    history: InstanceHistory | None = None
    inflight: InflightLog | None = None
    composer: Composer | None = None
    #: Only while chief's desktop is closed.
    give_way: GiveWay | None = None
    #: A shutdown cancels its wait or pending restart for good.
    restart: RestartController | None = None
    #: Run once the adapters are up, so a check can message the owner.
    boot_checks: tuple[Callable[[], Awaitable[None]], ...] = ()

    async def start(self) -> None:
        """Start the adapters and services, connect the MCP servers, then iMessage.

        A server that fails to connect is logged and skipped.
        """
        # Fail closed on monitors written before the scoping rule (#285).
        await self.monitor_service.disable_unscoped()
        await self.socket_adapter.start()
        await self.web_adapter.start()
        self.cron_service.start()
        self.idle_service.start()
        self.cleanup.start()
        self.quiet.start()
        self.skills_poller.start()
        self.decisions.start()
        if self.peers is not None:
            self.peers.router.start()
        if self.web_server is not None:
            await self.web_server.start()
        await self.worktrees.start()
        for check in self.boot_checks:
            await check()
        await self.mcp_manager.connect_boot(self.mcp_configs)
        # Last: a text counts as read once polled, so a release reverted after
        # that, with its database put back, would lose it.
        if self.imessage_adapter is not None:
            await self.imessage_adapter.start()

    def begin_stop(self) -> None:
        """Start a shutdown: no restart may exec from here on.

        Call it before anything is cancelled: a card closed by a cancel keeps its
        row, and a restart waiting on subagents is dropped, not run.
        """
        self.cards.approvals.begin_stop()
        if self.restart is not None:
            self.restart.close()

    async def stop(self) -> None:
        """Stop every service and adapter, then dispose the database engine."""
        self.begin_stop()
        # Before the adapters and the store close: a running turn needs them.
        await self.dispatcher.aclose()
        # First: a /session --message turn still needs the MCP servers, the
        # adapters and the store, so it is cancelled before any of them close.
        await self.sessions.aclose()
        # Its updates read and write the database, so they end before the engine does.
        await self.statuses.aclose()
        if self.composer is not None:
            await self.composer.aclose()
        await self.worktrees.aclose()  # it writes to leaders through the peers
        await self.mcp_manager.stop()
        # End every web UI /events stream BEFORE stopping the web server: its
        # graceful shutdown waits for open connections, and those streams only
        # end on hub.close() — closing the hub after it deadlocked every
        # restart made while a web UI tab was open.
        self.hub.close()
        if self.web_server is not None:
            await self.web_server.stop()
        await self.cron_service.stop()
        await self.idle_service.stop()
        await self.cleanup.stop()
        await self.quiet.stop()
        await self.skills_poller.stop()
        await self.decisions.stop()
        if self.peers is not None:
            await self.peers.aclose()
        if self.imessage_adapter is not None:
            await self.imessage_adapter.stop()
        await self.web_adapter.stop()
        await self.socket_adapter.stop()
        await self.shell_service.aclose()
        # Last, once nothing can start more of them: they use the database.
        await self.dispatcher.finish()
        await self.cards.approvals.aclose()
        await self.outage.drain()
        await self.engine.dispose()
