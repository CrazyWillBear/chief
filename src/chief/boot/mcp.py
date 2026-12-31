"""Boot phase for MCP: the server configs, the OAuth broker, and the manager."""

from functools import cache, partial
from pathlib import Path

from chief.audit import AuditLog
from chief.boot.wiring import Core
from chief.commands import CommandSet
from chief.config import Config
from chief.dispatch import Dispatcher
from chief.handover import DESKTOP_CLOSED, desktop_closed
from chief.mcpclient.auth_tools import register_auth_surface
from chief.mcpclient.config import ServerConfig, server_config_from_entry
from chief.mcpclient.manager import McpManager
from chief.mcpclient.oauth import OAuthBroker
from chief.mcpclient.oauth_types import CALLBACK_PATH, REDIRECT_HOST, Surface
from chief.owner import primary_target
from chief.persistence.private_files import MCP_OAUTH_NOTIFIED
from chief.persistence.state_dir import state_dir
from chief.policy import owner_audience

TOKEN_DIR = Path("secrets/mcp-oauth")


def build_mcp_configs(config: Config) -> tuple[ServerConfig, ...]:
    """Parse the ``mcp_servers`` entries into server configs.

    A malformed entry, or one whose ``${secret:}`` resolves to nothing, is
    dropped and logged by ``server_config_from_entry``, not raised.

    Args:
        config: Daemon config holding ``mcp_servers``.

    Returns:
        One config per well-formed entry.
    """
    return tuple(
        sc
        for name, entry in config.mcp_servers.items()
        if (sc := server_config_from_entry(name, entry)) is not None
    )


def build_broker(
    config: Config, dispatcher: Dispatcher, audit: AuditLog
) -> OAuthBroker:
    """Build the OAuth broker for ``config``.

    Links and notices go out through the dispatcher's adapters; the redirect
    points back at the web UI's callback.

    Args:
        config: Daemon config (owner handles, web port, database path).
        dispatcher: Source of the adapter for each channel.
        audit: Log that records each login step.

    Returns:
        A broker wired to send through ``dispatcher``.
    """
    primary = primary_target(config)

    async def send(surface: Surface, text: str) -> None:
        # Nothing is auto-sent to a non-owner audience, whoever triggered the
        # turn (PRD #308), and a login link is no exception: asked for where the
        # surface reaches a non-owner, it goes to the owner's primary surface,
        # naming the thread.
        channel, thread = surface
        if not owner_audience(channel, thread, config.imessage_owner_handles):
            text = f"{text}\n\n[asked in thread {thread}]"
            channel, thread = primary
        await dispatcher.adapter(channel).send(thread, text)

    return OAuthBroker(
        send=send,
        audit=audit,
        notice_to=primary,
        redirect_uri=f"http://{REDIRECT_HOST}:{config.web_port}{CALLBACK_PATH}",
        token_dir=TOKEN_DIR,
        notified_path=state_dir(config.db_path) / MCP_OAUTH_NOTIFIED,
    )


def build_mcp(
    config: Config,
    core: Core,
    commands: CommandSet,
    audit: AuditLog,
    server_of: dict[str, str],
    opt_in_servers: list[str],
) -> tuple[McpManager, tuple[ServerConfig, ...], OAuthBroker]:
    """Build the MCP manager, its server configs and the OAuth broker.

    MCP servers are pure config: the agent adds one by editing the
    ``mcp_servers`` key (then ``restart``), and it connects on the next boot.
    An ``auth: oauth`` server logs in through the broker built here. Its
    ``server_login`` tools, ``/login`` ``/logout`` commands and "needs login"
    hint are registered only when some server needs them, so an install without
    one keeps its toolset as it was.

    Args:
        config: Daemon config.
        core: Core wiring whose registry, dispatcher and hooks are used.
        commands: Slash-command set that gets ``/login`` and ``/logout``.
        audit: Log that records each login step.
        server_of: The manager records each tool's server in it, for the gate.
        opt_in_servers: The ``opt_in`` servers' names, which the manager keeps up to
            date for the permission groups.

    Returns:
        The manager, the parsed server configs and the broker.
    """
    broker = build_broker(config, core.dispatcher, audit)
    mcp_configs = build_mcp_configs(config)
    if desktop_closed():
        for server in mcp_configs:
            if server.needs_desktop:
                core.registry.turn_off(f"mcp_{server.name}_", DESKTOP_CLOSED)
        mcp_configs = tuple(sc for sc in mcp_configs if not sc.needs_desktop)
    # Once: there from the first server that needs it.
    auth_surface = cache(
        partial(register_auth_surface, broker, core.registry, commands, core.hooks)
    )
    if any(sc.auth == "oauth" for sc in mcp_configs):
        auth_surface()
    return (
        McpManager(
            core.registry,
            broker,
            core.manager.mcp.opt_in,
            core.manager.mcp.registered,
            server_of,
            opt_in_servers,
            auth_surface,
        ),
        mcp_configs,
        broker,
    )
