"""Warning the owner of names a server no longer reads from the instance.

A stdio server with no ``cwd`` whose command names no path of the instance starts in
chief's code folder, so a bare argument or a relative ``env`` value that names a file of
the instance doesn't find it there. The arguments are left as written; the owner is
told, once per server.
"""

import asyncio
import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path

from chief.mcpclient.config import ServerConfig, arguments, start_dir
from chief.mcpclient.oauth_notice import NOTICE_TIMEOUT_SECONDS, Tell
from chief.mcpclient.told import ToldNames

logger = logging.getLogger(__name__)


def from_instance(config: ServerConfig, home: Path) -> list[str]:
    """What names a file of the instance for a server that starts elsewhere.

    Args:
        config: The server.
        home: The instance dir, resolved.

    Returns:
        Its bare arguments and ``env`` keys that do; no ``env`` value is quoted.
    """
    if config.cwd or not config.command:
        return []
    if start_dir(config.command, None, home) == home:
        return []
    named = [
        (f"argument {json.dumps(word)}", word) for word in arguments(config.command[1:])
    ]
    named += [(f"env {key}", str(value)) for key, value in (config.env or {}).items()]
    return [
        label
        for label, word in named
        if word and not os.path.isabs(word) and os.path.exists(home / word)
    ]


class StartNotices:
    """Tells the owner about each such server once, across restarts."""

    def __init__(self, tell: Tell, path: Path, home: Path) -> None:
        """Load who was already told from ``path``.

        Args:
            tell: Says a text to the owner; raises if it could not.
            path: Json file holding the names already told.
            home: The instance dir, resolved.
        """
        self._tell = tell
        self._home = home
        self._told = ToldNames(path)

    async def warn(self, servers: Iterable[ServerConfig]) -> None:
        """Tell the owner of the servers not yet told about; a failure stays due.

        Args:
            servers: The servers that start or were started.
        """
        for server in servers:
            if server.name in self._told:
                continue
            if not (names := from_instance(server, self._home)):
                continue
            text = (
                f"MCP server {json.dumps(server.name)} starts in chief's code folder, "
                f"so {', '.join(names)} no longer reads from {self._home}. Give an "
                "absolute path there, or set the server's cwd. A server using files in "
                "the instance starts only with a restart."
            )
            try:
                await asyncio.wait_for(self._tell(text), NOTICE_TIMEOUT_SECONDS)
            except Exception:
                logger.exception("could not warn about mcp server %s", server.name)
                continue
            self._told.add(server.name)
