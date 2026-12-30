"""The owner's way into an MCP login: two tools, two slash commands, one hint.

``server_login`` / ``server_login_complete`` let the model act on "connect
robinhood". ``/login`` and ``/logout`` do the same with no model call, so an
address the owner pastes back never enters a transcript. A pre-turn hook tells
the model which servers are waiting. The login link itself is sent straight to
the asking conversation by the broker; the model is only ever told it went out.
"""

from typing import Protocol

from chief.adapters.base import Message
from chief.commands import CommandHandler
from chief.hooks.context import TurnContext
from chief.hooks.registry import HookRegistry
from chief.mcpclient.oauth import OAuthBroker
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

HOOK_NAME = "core-mcp-auth"
LOGIN_USAGE = "usage: /login <server>  or  /login <server> <address you were sent to>"
LOGOUT_USAGE = "usage: /logout <server>"

_LOGIN = ToolSpec(
    name="server_login",
    description=(
        "Start the OAuth login for an MCP server that needs one (the context "
        "lists those). Sends the owner a login link on THIS conversation — you "
        "never see the link. Call it when the owner asks to connect or use that "
        "server. They approve it in a browser and send back the address the "
        "browser ends up on (it starts with http://127.0.0.1); then call "
        "server_login_complete with that address exactly as sent."
    ),
    parameters={
        "type": "object",
        "properties": {"server": {"type": "string"}},
        "required": ["server"],
    },
)
_COMPLETE = ToolSpec(
    name="server_login_complete",
    description=(
        "Finish an MCP server login with the address the owner sent back after "
        "approving it (it starts with http://127.0.0.1). Pass `callback_url` "
        "exactly as sent."
    ),
    parameters={
        "type": "object",
        "properties": {
            "server": {"type": "string"},
            "callback_url": {"type": "string"},
        },
        "required": ["server", "callback_url"],
    },
)


class CommandRegistry(Protocol):
    """Where slash commands are registered."""

    def register(self, name: str, handler: CommandHandler) -> None:
        """Register ``handler`` as the slash command ``name``.

        Args:
            name: Command name, without the slash.
            handler: Coroutine that runs the command.
        """
        ...


def register_auth_surface(
    broker: OAuthBroker,
    registry: ToolRegistry,
    commands: CommandRegistry,
    hooks: HookRegistry,
) -> None:
    """Expose ``broker`` as tools, slash commands and a pre-turn hint.

    Args:
        broker: The OAuth broker the tools and commands drive.
        registry: Tool registry that gets ``server_login`` and its completion.
        commands: Registry that gets ``/login`` and ``/logout``.
        hooks: Registry that gets the pre-turn hint naming waiting servers.
    """

    async def server_login(server: str, context: ToolContext | None = None) -> str:
        if context is None:
            return "error: server_login needs a session context"
        return await broker.start_login(server, (context.channel, context.thread_key))

    async def server_login_complete(server: str, callback_url: str) -> str:
        return (await broker.complete_login(callback_url, server)).message

    registry.register(Tool(_LOGIN, server_login, wants_context=True))
    registry.register(Tool(_COMPLETE, server_login_complete))

    async def login(args: str, message: Message) -> str:
        parts = args.split()
        if len(parts) == 1:
            return await broker.start_login(
                parts[0], (message.channel, message.thread_key)
            )
        if len(parts) == 2:
            return (await broker.complete_login(parts[1], parts[0])).message
        return LOGIN_USAGE

    async def logout(args: str, message: Message) -> str:
        parts = args.split()
        return await broker.logout(parts[0]) if len(parts) == 1 else LOGOUT_USAGE

    commands.register("login", login)
    commands.register("logout", logout)

    async def waiting(_turn: TurnContext) -> str | None:
        names = broker.needs_auth()
        if not names:
            return None
        return (
            f"MCP servers needing login: {', '.join(names)} "
            "(call server_login when the owner asks to use one)"
        )

    hooks.register_pre_turn(HOOK_NAME, waiting)
