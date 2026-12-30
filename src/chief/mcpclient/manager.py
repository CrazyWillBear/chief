"""MCP server connections: discovery, tool registration, supervision.

Each server runs in its own background task (a ``Supervisor``) that holds the
transport open (spawning and supervising the child process for stdio) and
reconnects with backoff when it dies. Discovered tools register as
``mcp_<server>_<tool>``.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from chief.mcpclient.config import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    ServerConfig,
    server_config_from_entry,
)
from chief.mcpclient.supervisor import Supervisor
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import (
    FilteredDispatcher,
    Tool,
    ToolContext,
    ToolDispatcher,
    ToolRegistry,
    matches,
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


def mcp_hidden(name: str, registered: set[str], hidden: tuple[str, ...]) -> bool:
    """Whether a session's hide globs drop this tool; a native tool never is.

    Args:
        name: The tool's name.
        registered: Registered names of every MCP tool.
        hidden: The session's hide globs, which win over opt-in ones.
    """
    return name in registered and matches(name, hidden)


def mcp_offered(
    name: str,
    *,
    opt_in: set[str],
    registered: set[str],
    shown: tuple[str, ...],
    hidden: tuple[str, ...],
) -> bool:
    """Whether a session with these MCP globs is offered a tool.

    Args:
        name: The tool's name.
        opt_in: Registered names of ``opt_in`` servers' tools.
        registered: Registered names of every MCP tool.
        shown: The session's opt-in globs.
        hidden: The session's hide globs.
    """
    if mcp_hidden(name, registered, hidden):
        return False
    return name not in opt_in or matches(name, shown)


class McpVisibility(FilteredDispatcher):
    """A session's tools minus the MCP tools it may not see.

    A tool is dropped when the session's hide globs match it (any MCP server,
    winning over opt-in), or when it belongs to an ``opt_in`` server and the
    session's opt-in globs don't list it.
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
    ) -> None:
        """Filter a session's dispatcher.

        Args:
            inner: The session's dispatcher.
            opt_in: Registered names of ``opt_in`` servers' tools (live).
            shown: Returns the session's current opt-in globs.
            registered: Registered names of every MCP tool (live); hide globs
                only ever drop these, so a native tool can't be hidden.
            hidden: Returns the session's current hide globs.
        """
        super().__init__(inner)
        self._opt_in = opt_in
        self._shown = shown
        self._registered = registered
        self._hidden = hidden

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


class McpManager:
    """Owns every MCP connection and its registered tools."""

    def __init__(
        self,
        registry: ToolRegistry,
        broker: "OAuthBroker | None" = None,
        opt_in_tools: set[str] | None = None,
        mcp_tools: set[str] | None = None,
        server_of: dict[str, str] | None = None,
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
        """
        self._registry = registry
        self._broker = broker
        self._opt_in = opt_in_tools if opt_in_tools is not None else set()
        self._names = mcp_tools if mcp_tools is not None else set()
        self._server_of = server_of if server_of is not None else {}
        self._links: dict[str, Supervisor] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def connect(self, config: ServerConfig) -> int:
        """Start supervising a server and wait until it is ready.

        Args:
            config: The server to connect.

        Returns:
            The number of tools registered from the server.

        Raises:
            ValueError: If the server is already connected, or needs OAuth and
                there is no broker.
            TimeoutError: If the server is not ready within ``config.timeout``.
        """
        if config.name in self._tasks:
            raise ValueError(f"mcp server '{config.name}' already connected")
        if config.auth == "oauth":
            if self._broker is None:
                raise ValueError(f"mcp server '{config.name}' needs an OAuth broker")
            self._broker.register(config)
        ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        link = Supervisor(config, self._register_tools, self._broker)
        self._links[config.name] = link
        task = asyncio.create_task(link.supervise(ready))
        self._tasks[config.name] = task
        try:
            return await asyncio.wait_for(ready, config.timeout)
        except BaseException as exc:
            # Cancel and await the task, or it keeps retrying forever, leaked,
            # with nothing left holding a reference to stop it. Any failure
            # clears the name, so a retry is not "already connected".
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._tasks.pop(config.name, None)
            self._links.pop(config.name, None)
            if not isinstance(exc, TimeoutError):
                raise
            if config.auth == "oauth" and self._broker is not None:
                self._broker.disabled(config.name)  # nothing is running it now
            raise TimeoutError(
                f"mcp server {config.name} did not connect within {config.timeout:g}s"
            ) from None

    async def stop(self) -> None:
        """Cancel every supervising task and forget all connections."""
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._links.clear()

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
                name=f"mcp_{server}_{tool.name}",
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
            link = self._links.get(server)
            if link is None:
                return f"error: mcp server '{server}' is not connected"
            return await link.call(tool_name, arguments, meta)

        return call
