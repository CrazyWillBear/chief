"""MCP server connections: discovery, tool registration, supervision.

Each server runs in its own background task (a ``Supervisor``) that holds the
transport open (spawning and supervising the child process for stdio) and
reconnects with backoff when it dies. Discovered tools register as
``mcp_<server>_<tool>``.
"""

import asyncio
import logging
from collections.abc import Callable, Collection, Iterable, Sequence, Set
from typing import TYPE_CHECKING, Any

from chief.agent.mcp_globs import mcp_hidden, mcp_offered
from chief.mcpclient.config import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    ServerConfig,
    server_config_from_entry,
    tool_prefix,
)
from chief.mcpclient.supervisor import Supervisor
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import (
    FilteredDispatcher,
    Tool,
    ToolContext,
    ToolDispatcher,
    ToolRegistry,
)

if TYPE_CHECKING:
    from chief.mcpclient.oauth import OAuthBroker

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "McpManager",
    "ServerConfig",
    "server_config_from_entry",
]


class McpVisibility(FilteredDispatcher):
    """A session's tools minus the MCP tools it may not see.

    A tool is dropped when the session's hide globs match it (any MCP server,
    winning over opt-in), or when it belongs to an ``opt_in`` server and the
    session's opt-in globs don't list it, nor its permission groups name it.
    """

    refusal = (
        "error: tool '{name}' is not enabled for this session (its MCP server "
        "is opt_in; enable it with session action=mcp)"
    )

    def __init__(
        self,
        inner: ToolDispatcher,
        *,
        opt_in: set[str],
        shown: Callable[[], tuple[str, ...]],
        registered: set[str],
        hidden: Callable[[], tuple[str, ...]] = tuple,
        named: Callable[[str], bool] = lambda name: False,
        granted: Set[str] = frozenset(),
    ) -> None:
        """Filter a session's dispatcher.

        Args:
            inner: The session's dispatcher.
            opt_in: Registered names of ``opt_in`` servers' tools (live).
            shown: Returns the session's current opt-in globs.
            registered: Registered names of every MCP tool (live); hide globs
                only ever drop these, so a native tool can't be hidden.
            hidden: Returns the session's current hide globs.
            named: Whether the session's permission groups name a tool now.
            granted: Tools the owner approved for this dispatcher, seen whatever
                the globs say.
        """
        super().__init__(inner)
        self._opt_in = opt_in
        self._shown = shown
        self._registered = registered
        self._hidden = hidden
        self._named = named
        self._granted = granted

    def allowed(self, name: str) -> bool:
        """Admit every tool except a hidden one or an unlisted opt-in one.

        Args:
            name: The tool's name.

        Returns:
            Whether the session sees it.
        """
        return name in self._granted or mcp_offered(
            name,
            opt_in=self._opt_in,
            registered=self._registered,
            shown=self._shown(),
            hidden=self._hidden(),
            named=self._named,
        )

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run an admitted call; a hidden tool is refused as unavailable.

        Args:
            call: The tool call the model made.
            context: Passed through to the inner dispatcher.

        Returns:
            The tool's result, or a refusal for a filtered tool.
        """
        if self._is_hidden(call.name):
            # Hidden means invisible: no hint that it exists or how to enable it.
            return FilteredDispatcher.refusal.format(name=call.name)
        return await super().dispatch(call, context)

    def _is_hidden(self, name: str) -> bool:
        return mcp_hidden(name, self._registered, self._hidden())


#: How long a connection gets to end before it is left to end on its own.
CLOSE_SECONDS = 10.0


class Connection:
    """One server's connection: its supervisor, and the tools it last listed."""

    link: Supervisor
    task: asyncio.Task[None]

    def __init__(
        self,
        config: ServerConfig,
        build: Callable[[ServerConfig, Any], list[Tool]],
        register: Callable[[ServerConfig, list[Tool]], int],
    ) -> None:
        """Start with nothing listed and nothing shown.

        Args:
            config: The server's config.
            build: Makes the tools a listing gives; raises on a bad listing.
            register: Puts them into the registry; returns how many.
        """
        self.config = config
        self._build = build
        self._register = register
        self.tools: list[Tool] = []
        self.shown = False

    @property
    def up(self) -> bool:
        """Whether it still serves, or waits for a sign-in."""
        waiting = self.link.connected or self.config.auth == "oauth"
        return waiting and not self.task.done()

    def take(self, config: ServerConfig, listing: Any) -> int:
        """Keep what the server lists on a connect, and show it if it is in use.

        Args:
            config: The server's config.
            listing: Its answer to a tool listing.

        Returns:
            How many tools it has, or has registered if it is in use.
        """
        # Built here, so that a bad listing fails the connect and never a swap.
        self.tools = self._build(config, listing)
        return self._register(config, self.tools) if self.shown else len(self.tools)


class McpManager:
    """Owns every MCP connection and its registered tools."""

    def __init__(
        self,
        registry: ToolRegistry,
        broker: "OAuthBroker | None" = None,
        opt_in_tools: set[str] | None = None,
        mcp_tools: set[str] | None = None,
        server_of: dict[str, str] | None = None,
        opt_in_servers: list[str] | None = None,
        on_oauth: Callable[[], None] = lambda: None,
    ) -> None:
        """Create a manager with no connections yet.

        Args:
            registry: Registry that receives each discovered tool.
            broker: OAuth broker for servers with ``auth: oauth``.
            opt_in_tools: Filled with the registered names of ``opt_in``
                servers' tools; the session tool filter reads it live.
            mcp_tools: Filled with the registered names of every MCP tool,
                for the session hide filter.
            server_of: Filled with each registered tool's server name (live);
                the gate reads it, as a tool name doesn't say which server.
            opt_in_servers: The ``opt_in`` servers' names, kept up to date in place;
                the permission groups read it live.
            on_oauth: Called before an ``auth: oauth`` server connects, so that what
                the owner signs in with is there when it asks for a login.
        """
        self._registry = registry
        self._broker = broker
        self._opt_in = opt_in_tools if opt_in_tools is not None else set()
        self._names = mcp_tools if mcp_tools is not None else set()
        self._server_of = server_of if server_of is not None else {}
        self._opt_in_servers = opt_in_servers if opt_in_servers is not None else []
        self._servers: dict[str, Connection] = {}
        # Every supervising task, those of prepared and of ending servers too.
        self._tasks: set[asyncio.Task[None]] = set()
        self._on_oauth = on_oauth
        self._stopped = False
        # The names each server was last warned it can't have.
        self._told: dict[str, list[str]] = {}
        #: Whether :meth:`connect_boot` has been through its servers.
        self.booted = False
        #: Why each server that could not start did not, by its name.
        self.failed: dict[str, str] = {}

    async def connect(self, config: ServerConfig) -> int:
        """Start supervising a server, wait until it is ready and show its tools.

        Args:
            config: The server to connect.

        Returns:
            The number of tools registered from the server.

        Raises:
            ValueError: If the server is already connected, or needs OAuth and
                there is no broker.
            TimeoutError: If the server is not ready within ``config.timeout``.
        """
        if config.name in self._servers:
            raise ValueError(f"mcp server '{config.name}' already connected")
        try:
            server = await self.prepare(config)
        except Exception as error:
            self.failed[config.name] = str(error)
            raise
        return self._adopt(server, last_wins=True)

    async def connect_boot(self, configs: Iterable[ServerConfig]) -> None:
        """Connect the configured servers one by one; a failure is logged.

        A dead sidecar must not keep the whole daemon down.

        Args:
            configs: The servers to connect.
        """
        for config in configs:
            try:
                await self.connect(config)
            except Exception:
                logger.exception("mcp server %s failed to connect", config.name)
        self.booted = True

    async def prepare(self, config: ServerConfig) -> "Connection":
        """Connect a server beside those that run, without showing its tools.

        It may be a changed one, whose old connection goes on until :meth:`swap`.
        What is prepared is either swapped in or given to :meth:`discard`.

        Args:
            config: The server to connect.

        Raises:
            ValueError: If it needs OAuth and there is no broker, or one of that
                name with a login runs: logins are kept by name.
            TimeoutError: If it is not ready within ``config.timeout``.
        """
        if self._stopped:
            raise RuntimeError("chief is stopping")
        if config.auth == "oauth":
            if self._broker is None:
                raise ValueError(f"mcp server '{config.name}' needs an OAuth broker")
            running = self._servers.get(config.name)
            if running is not None and running.config.auth == "oauth":
                raise ValueError(f"mcp server '{config.name}' is still connected")
            self._broker.register(config)
            self._on_oauth()
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        server = Connection(config, self._build_tools, self._register_tools)
        server.link = Supervisor(config, server.take, self._broker)
        server.task = asyncio.create_task(server.link.supervise(ready))
        self._tasks.add(server.task)
        server.task.add_done_callback(self._tasks.discard)
        try:
            # The task too: a stop ends it, and then nothing resolves ``ready``.
            first: set[asyncio.Future[Any]] = {ready, server.task}
            await asyncio.wait(
                first,
                timeout=config.timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not ready.done():
                named = f"mcp server {config.name}"
                if server.task.done():
                    raise RuntimeError(f"{named} was stopped as it started")
                timeout = f"{config.timeout:g}s"
                raise TimeoutError(f"{named} did not connect within {timeout}")
            ready.result()
        except BaseException:
            # Cancel and await the task, or it keeps retrying forever, leaked,
            # with nothing left holding a reference to stop it.
            server.task.cancel()
            if config.auth == "oauth" and self._broker is not None:
                self._broker.disabled(config.name)  # nothing is running it now
            await asyncio.wait({server.task}, timeout=CLOSE_SECONDS)
            raise
        return server

    async def discard(self, server: "Connection") -> None:
        """End a prepared server that is not wanted after all.

        Args:
            server: What :meth:`prepare` returned.
        """
        server.task.cancel()
        if server.config.auth == "oauth":
            self._forget_login(server.config.name, "chief did not add the server")
        await asyncio.wait({server.task}, timeout=CLOSE_SECONDS)

    def swap(
        self, prepared: Sequence["Connection"], removed: Iterable[str]
    ) -> list[asyncio.Task[None]]:
        """Show prepared servers and take away others, in one step.

        Nothing here waits, so no call sees half of it. A prepared server replaces the
        running one of its name; any other server keeps its tools. A tool name a server
        has stays with it. One that comes free goes to a server that lists it too.

        Args:
            prepared: From :meth:`prepare`.
            removed: Names of servers to take away; one that failed to start is
                forgotten.

        Returns:
            The old connections' tasks, which are ending; a caller may wait for them.
        """
        new = {server.config.name: server.config for server in prepared}
        leaving = sorted({*removed, *new})
        had = {t for t, server in self._server_of.items() if server in new}
        held = {(self._server_of[tool], tool) for tool in had}
        ending = [
            task for name in leaving if (task := self._take_away(name, new.get(name)))
        ]
        # First what each had before, or the list's order would say who gets it.
        for server in prepared:
            name = server.config.name
            own = [t for t in server.tools if (name, t.spec.name) in held]
            self._register_tools(server.config, own)
        for server in prepared:
            self._adopt(server)
        # Those left alone, for the names that came free.
        for name, server in self._servers.items():
            if name not in new:
                self._register_tools(server.config, server.tools)
        return ending

    async def stop(self) -> None:
        """Cancel every supervising task and forget all connections, for good."""
        self._stopped = True
        tasks = [*self._tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=CLOSE_SECONDS)
        self._servers.clear()

    def tools(self, server: str) -> list[str]:
        """The names of a server's registered tools."""
        return [t for t, owner in self._server_of.items() if owner == server]

    def skipped(self, server: str) -> list[str]:
        """The names a server lists but another server has."""
        running = self._servers.get(server)
        names = [tool.spec.name for tool in running.tools] if running else []
        return [name for name in names if self._server_of.get(name) != server]

    def _adopt(self, server: "Connection", *, last_wins: bool = False) -> int:
        """Show a prepared server's tools; its later reconnects do so themselves."""
        name = server.config.name
        self._servers[name] = server
        self.failed.pop(name, None)
        self._registry.turn_on(tool_prefix(name))
        if server.config.opt_in and name not in self._opt_in_servers:
            self._opt_in_servers.append(name)
        server.shown = True
        return self._register_tools(server.config, server.tools, last_wins=last_wins)

    def _take_away(
        self, name: str, successor: ServerConfig | None
    ) -> asyncio.Task[None] | None:
        """Drop a server with all that is recorded of it; its task, if it ran."""
        self.failed.pop(name, None)
        self._unregister(name)
        self._told.pop(name, None)
        if name in self._opt_in_servers:
            self._opt_in_servers.remove(name)
        if successor is None:
            why = f"mcp server '{name}' was removed from chief's config"
            self._registry.turn_off(tool_prefix(name), why)
        if successor is None or successor.auth != "oauth":
            # By name: one that failed to start has a login record too.
            what = "removed from" if successor is None else "changed in"
            self._forget_login(name, f"the server was {what} chief's config")
        server = self._servers.pop(name, None)
        if server is None:
            return None
        server.task.cancel()
        return server.task

    def _unregister(self, server: str, keep: Collection[str] = ()) -> None:
        """Take a server's tools away, except those named in ``keep``."""
        owned = [t for t, owner in self._server_of.items() if owner == server]
        for tool in owned:
            if tool not in keep:
                self._registry.unregister(tool)
                del self._server_of[tool]
                self._names.discard(tool)
                self._opt_in.discard(tool)

    def _forget_login(self, name: str, why: str) -> None:
        if self._broker is not None:
            self._broker.forget(name, why)

    def _build_tools(self, config: ServerConfig, listing: Any) -> list[Tool]:
        """Make the listed tools that pass the server's filters."""
        server = config.name
        tools = [tool for tool in listing.tools if config.tool_enabled(tool.name)]
        stale = config.unmatched_globs([tool.name for tool in listing.tools])
        if stale:
            # A typo'd include silently drops a tool the owner meant to keep.
            logger.warning(
                "mcp server %s: tool filter globs match no tool: %s",
                server,
                ", ".join(stale),
            )
        if len(tools) < len(listing.tools):
            logger.info(
                "mcp server %s: uses %d of %d tools (include/exclude_tools)",
                server,
                len(tools),
                len(listing.tools),
            )
        built = []
        for tool in tools:
            spec = ToolSpec(
                name=f"{tool_prefix(server)}{tool.name}",
                description=tool.description or "",
                parameters=tool.inputSchema,
            )
            props = (tool.inputSchema or {}).get("properties") or {}
            if config.session_context and "context" in props:
                logger.warning(
                    "mcp server %s tool %s takes an argument named 'context'; "
                    "session_context replaces it with chief's session context",
                    server,
                    tool.name,
                )
            handler = self._make_handler(server, tool.name, config.session_context)
            built.append(Tool(spec, handler, wants_context=config.session_context))
        return built

    def _register_tools(
        self, config: ServerConfig, tools: list[Tool], *, last_wins: bool = False
    ) -> int:
        """Register a server's tools; returns how many.

        ``mcp_<server>_<tool>`` can name tools of two servers. Only at boot
        (``last_wins``) does a server take a name another has: later the owner's saved
        "always" for that name would go to it unasked.
        """
        server, taken = config.name, []
        self._unregister(server, {tool.spec.name for tool in tools})  # not listed now
        for tool in tools:
            name = tool.spec.name
            if not last_wins and self._server_of.get(name, server) != server:
                taken.append(name)
                continue
            self._names.add(name)
            self._server_of[name] = server
            if config.opt_in:
                self._opt_in.add(name)
            self._registry.register(tool, replace=True)
        if taken and self._told.get(server) != taken:
            self._told[server] = taken
            logger.warning(
                "mcp server %s: not registered, another server has the name: %s",
                server,
                ", ".join(taken),
            )
        return len(tools) - len(taken)

    def _make_handler(
        self, server: str, tool_name: str, session_context: bool = False
    ) -> Any:
        async def call(**arguments: Any) -> str:
            meta = None
            if session_context:
                context: ToolContext | None = arguments.pop("context", None)
                if context is not None:
                    meta = {
                        "chief/thread": context.thread_key,
                        "chief/channel": context.channel,
                    }
            running = self._servers.get(server)
            if running is None:
                return f"error: mcp server '{server}' is not connected"
            return await running.link.call(tool_name, arguments, meta)

        return call
