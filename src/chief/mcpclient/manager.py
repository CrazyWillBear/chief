"""MCP server connections: discovery, tool registration, supervision.

Each server runs in its own background task (a ``Supervisor``) that holds the
transport open (spawning and supervising the child process for stdio) and
reconnects with backoff when it dies. Discovered tools register as
``mcp_<server>_<tool>``.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any

from chief.agent.mcp_globs import mcp_hidden, mcp_offered
from chief.mcpclient.config import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    ServerConfig,
    server_config_from_entry,
)
from chief.mcpclient.supervisor import RegisterTools, Supervisor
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
        """
        super().__init__(inner)
        self._opt_in = opt_in
        self._shown = shown
        self._registered = registered
        self._hidden = hidden
        self._named = named

    def allowed(self, name: str) -> bool:
        """Admit every tool except a hidden one or an unlisted opt-in one.

        Args:
            name: The tool's name.

        Returns:
            Whether the session sees it.
        """
        return mcp_offered(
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


def _prefix(server: str) -> str:
    """What the names of a server's tools start with."""
    return f"mcp_{server}_"


class Connection:
    """One server's connection: its supervisor, and the tools it last listed."""

    link: Supervisor
    task: asyncio.Task[None]

    def __init__(self, config: ServerConfig, register: RegisterTools) -> None:
        """Start with nothing listed and nothing shown.

        Args:
            config: The server's config.
            register: Puts a listing's tools into the registry.
        """
        self.config = config
        self._register = register
        self._listing: Any = None
        self._shown = False

    @property
    def tools(self) -> list[str]:
        """The full names of its tools that pass its filters."""
        listed = [] if self._listing is None else self._listing.tools
        allowed = [tool.name for tool in listed if self.config.tool_enabled(tool.name)]
        return [f"{_prefix(self.config.name)}{name}" for name in allowed]

    def take(self, config: ServerConfig, listing: Any) -> int:
        """Keep what the server lists on a connect, and show it if it is in use.

        Args:
            config: The server's config.
            listing: Its answer to a tool listing.

        Returns:
            How many of the tools pass its filters.
        """
        self._listing = listing
        return self._register(config, listing) if self._shown else len(self.tools)

    def show(self) -> None:
        """Register its tools, now and at each later connect."""
        self._shown = True
        if self._listing is not None:
            self._register(self.config, self._listing)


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
            on_oauth: Called as an ``auth: oauth`` server comes into use, for what the
                owner signs in with.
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
        self._adopt(server)
        return len(server.tools)

    async def prepare(self, config: ServerConfig) -> "Connection":
        """Connect a server beside those that run, without showing its tools.

        It may be a changed one, whose old connection goes on until :meth:`swap`.
        What is prepared is either swapped in or given to :meth:`discard`.

        Args:
            config: The server to connect.

        Raises:
            ValueError: If it needs OAuth and there is no broker, or one of that
                name runs: its login is kept by name, so two can't be told apart.
            TimeoutError: If it is not ready within ``config.timeout``.
        """
        if config.auth == "oauth":
            if self._broker is None:
                raise ValueError(f"mcp server '{config.name}' needs an OAuth broker")
            if config.name in self._servers:
                raise ValueError(f"mcp server '{config.name}' is still connected")
            self._broker.register(config)
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        server = Connection(config, self._register_tools)
        server.link = Supervisor(config, server.take, self._broker)
        server.task = asyncio.create_task(server.link.supervise(ready))
        self._tasks.add(server.task)
        server.task.add_done_callback(self._tasks.discard)
        try:
            await asyncio.wait_for(ready, config.timeout)
        except BaseException as exc:
            # Cancel and await the task, or it keeps retrying forever, leaked,
            # with nothing left holding a reference to stop it.
            server.task.cancel()
            await asyncio.gather(server.task, return_exceptions=True)
            if not isinstance(exc, TimeoutError):
                raise
            if config.auth == "oauth" and self._broker is not None:
                self._broker.disabled(config.name)  # nothing is running it now
            raise TimeoutError(
                f"mcp server {config.name} did not connect within {config.timeout:g}s"
            ) from None
        return server

    async def discard(self, server: "Connection") -> None:
        """End a prepared server that is not wanted after all.

        Args:
            server: What :meth:`prepare` returned.
        """
        server.task.cancel()
        self._forget_login(server.config)
        await asyncio.gather(server.task, return_exceptions=True)

    def swap(
        self, prepared: Sequence["Connection"], removed: Iterable[str]
    ) -> list[asyncio.Task[None]]:
        """Show prepared servers and take away others, in one step.

        Nothing here waits, so no call sees half of it. A prepared server replaces the
        running one of its name; any other server and its tools are left alone.

        Args:
            prepared: From :meth:`prepare`.
            removed: Names of servers to take away; one that failed to start is
                forgotten.

        Returns:
            The old connections' tasks, which are ending; a caller may wait for them.

        Raises:
            ValueError: If two servers would have a tool of the same name. Nothing
                has changed then.
        """
        gone = {*removed}
        leaving = gone | {server.config.name for server in prepared}
        owners = {n: s for n, s in self._server_of.items() if s not in leaving}
        for server in prepared:
            for tool in server.tools:
                if (other := owners.setdefault(tool, server.config.name)) != (
                    server.config.name
                ):
                    raise ValueError(
                        f"the tool {tool} of mcp server '{server.config.name}' is "
                        f"also one of '{other}'"
                    )
        ending = [
            task for name in sorted(leaving) if (task := self._take_away(name, gone))
        ]
        for server in prepared:
            self._adopt(server)
        return ending

    async def stop(self) -> None:
        """Cancel every supervising task and forget all connections."""
        tasks = [*self._tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._servers.clear()

    def _adopt(self, server: "Connection") -> None:
        """Show a prepared server's tools; its later reconnects do so themselves."""
        name = server.config.name
        self._servers[name] = server
        self.failed.pop(name, None)
        self._registry.turn_on(_prefix(name))
        if server.config.opt_in and name not in self._opt_in_servers:
            self._opt_in_servers.append(name)
        if server.config.auth == "oauth":
            self._on_oauth()
        server.show()

    def _take_away(self, name: str, gone: set[str]) -> asyncio.Task[None] | None:
        """Drop a server with all that is recorded of it; its task, if it ran."""
        self.failed.pop(name, None)
        for tool in [tool for tool, owner in self._server_of.items() if owner == name]:
            self._registry.unregister(tool)
            del self._server_of[tool]
            self._names.discard(tool)
            self._opt_in.discard(tool)
        if name in self._opt_in_servers:
            self._opt_in_servers.remove(name)
        if name in gone:
            why = f"mcp server '{name}' was removed from chief's config"
            self._registry.turn_off(_prefix(name), why)
        server = self._servers.pop(name, None)
        if server is None:
            return None
        server.task.cancel()
        if name in gone:
            self._forget_login(server.config)
        return server.task

    def _forget_login(self, config: ServerConfig) -> None:
        if config.auth == "oauth" and self._broker is not None:
            self._broker.forget(config.name)

    def _register_tools(self, config: ServerConfig, listing: Any) -> int:
        """Register the server's tools that pass its filters; returns how many."""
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
                "mcp server %s: registered %d of %d tools (include/exclude_tools)",
                server,
                len(tools),
                len(listing.tools),
            )
        for tool in tools:
            spec = ToolSpec(
                name=f"{_prefix(server)}{tool.name}",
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
            self._names.add(spec.name)
            self._server_of[spec.name] = server
            if config.opt_in:
                self._opt_in.add(spec.name)
            handler = self._make_handler(server, tool.name, config.session_context)
            self._registry.register(
                Tool(spec, handler, wants_context=config.session_context),
                replace=True,
            )
        return len(tools)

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
