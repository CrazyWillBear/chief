"""Opening an MCP server's transport and a session on it."""

from contextlib import AsyncExitStack
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from chief.mcpclient.config import ServerConfig, start_dir
from chief.safebin import exe
from chief.tools.nofollow import real_path


async def open_session(
    stack: AsyncExitStack, config: ServerConfig, auth: httpx.Auth | None = None
) -> ClientSession:
    """Open ``config``'s transport and an initialized session on it.

    Args:
        stack: Closes the transport and the session when it exits.
        config: The server to open.
        auth: Rides on a url server's requests (the OAuth provider); a stdio
            server has no use for it.

    Returns:
        The initialized session.

    Raises:
        ValueError: If the config has neither a url nor a command.
        chief.safebin.NoSafeBinary: The command names a program with no copy
            the shell couldn't have changed.
    """
    if config.url is not None:
        read, write, _ = await stack.enter_async_context(
            streamablehttp_client(config.url, headers=config.headers, auth=auth)
        )
    elif config.command:
        program = config.command[0]
        # The daemon's own cwd is the instance.
        home = real_path(Path.cwd())
        params = StdioServerParameters(
            # The daemon runs it unsandboxed, so a bare name never comes from
            # a PATH entry the shell can write.
            command=program if "/" in program else exe(program),
            args=list(config.command[1:]),
            env=config.env,
            cwd=start_dir(config.command, config.cwd, home),
        )
        read, write = await stack.enter_async_context(stdio_client(params))
    else:
        raise ValueError(f"mcp server {config.name} has no url or command")
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session
