"""One MCP server's connection.

Open it, register its tools, reconnect with backoff when it dies, and park on a
login wall.

An ``auth: oauth`` server that hits a real auth failure is parked as
``needs_auth`` until the owner asks to log in, and the next connect is that login
(see ``chief.mcpclient.oauth``) — once a stored refresh token has had one try.
"""

import asyncio
import logging
import re
import traceback
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mcp import ClientSession
from mcp.types import TextContent

from chief.mcpclient.config import ServerConfig, mask, mask_url
from chief.mcpclient.oauth_types import (
    LoginAttempt,
    NeedsAuth,
    find_needs_auth,
    leaf,
)
from chief.mcpclient.transport import open_session

if TYPE_CHECKING:
    from chief.mcpclient.oauth import OAuthBroker

logger = logging.getLogger(__name__)

_ADDRESS = re.compile(r"\w+://[^\s'\"]+")

RECONNECT_DELAY_SECONDS = 5.0
# Shorter values of a header or env entry are words, not secrets.
_SECRET_LENGTH = 6

#: ``(server config, tool listing) -> tool count`` — how a connection hands its
#: discovered tools to whoever owns the registry.
RegisterTools = Callable[[ServerConfig, Any], int]


@dataclass
class _Live:
    """The open session of one connection, and a flag that it has ended."""

    session: ClientSession
    gone: asyncio.Event


class Supervisor:
    """Keeps one server connected for as long as its task lives."""

    def __init__(
        self,
        config: ServerConfig,
        register_tools: RegisterTools,
        broker: "OAuthBroker | None" = None,
    ) -> None:
        """Create a supervisor for one server; nothing connects until ``supervise``.

        Args:
            config: The server to keep connected.
            register_tools: Hands the discovered tools to the registry's owner.
            broker: OAuth broker; used only when ``config.auth`` is ``oauth``.
        """
        self.config = config
        self._register_tools = register_tools
        self._broker = broker if config.auth == "oauth" else None
        self._live: _Live | None = None
        #: A login wall nobody asked for gets one refresh retry before it parks
        #: the server; set from that retry until a connection comes up.
        self._retrying = False

    async def supervise(self, ready: asyncio.Future[int]) -> None:
        """Run until cancelled: connect, hold, and recover.

        Args:
            ready: Resolved with the tool count on the first connect (0 when
                parked on a login), or failed if the server cannot start.
        """
        attempt: LoginAttempt | None = None
        try:
            while True:
                self._honor_pending_cancel()  # a teardown may have swallowed it
                try:
                    await self._serve_once(ready, attempt)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._honor_pending_cancel()
                    attempt, stop = await self._after_failure(exc, ready, attempt)
                    if stop:
                        return
        finally:
            self._drop()

    def _honor_pending_cancel(self) -> None:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            # A cancel delivered mid-teardown can surface as an ordinary
            # exception instead of CancelledError itself, e.g. a stdio
            # transport's task group wraps a sibling's BrokenResourceError around
            # the very cancellation that caused it. Honor the pending cancel
            # rather than retry, or the retry loop spins up a fresh, uncancellable
            # subprocess (connect()'s single task.cancel() is already spent).
            raise asyncio.CancelledError() from None

    async def _after_failure(
        self, exc: Exception, ready: asyncio.Future[int], attempt: LoginAttempt | None
    ) -> tuple[LoginAttempt | None, bool]:
        """Handle a dead connection; return ``(next login attempt, stop)``."""
        broker, name = self._broker, self.config.name
        if broker is not None:
            if attempt is not None and not attempt.connected:
                broker.login_failed(attempt, exc)  # the login itself broke
                return await self._await_login(ready, broker), False
            if find_needs_auth(exc):
                if self._retry_with_refresh(broker):
                    return None, False
                return await self._await_login(ready, broker), False
        self._drop()
        if not ready.done():
            trace = _trace(self.config, exc)
            logger.error("mcp server %s failed to start\n%s", name, trace)
            why = _reason(self.config, exc)
            failed = f"mcp server {name} failed to start: {why}"
            ready.set_exception(RuntimeError(failed))
            if broker is not None:
                broker.disabled(name)
            return None, True
        if broker is not None:
            broker.disconnected(name)
        logger.error(
            "mcp server %s connection failed; retrying in %ss\n%s",
            name,
            RECONNECT_DELAY_SECONDS,
            _trace(self.config, exc),
        )
        await asyncio.sleep(RECONNECT_DELAY_SECONDS)
        return None, False

    def _retry_with_refresh(self, broker: "OAuthBroker") -> bool:
        """Give the stored refresh token one try before parking on a login wall."""
        # The access token may only have been turned away early, or never named
        # an expiry; a refresh the server refuses meets the same wall and parks.
        # The dead connection is not dropped, so a call in flight on it waits for
        # the outcome and learns which.
        name = self.config.name
        if self._retrying or not broker.force_refresh(name):
            return False
        logger.info("mcp server %s turned its login away; trying a refresh first", name)
        self._retrying = True
        broker.disconnected(name)
        return True

    async def _await_login(
        self, ready: asyncio.Future[int], broker: "OAuthBroker"
    ) -> LoginAttempt:
        """Park on the login wall; return the ``/login`` that lifts it."""
        name = self.config.name
        notify = broker.needs_login(name)
        logger.info("mcp server %s needs login; waiting for the owner", name)
        self._drop()  # in-flight calls learn why, now that the state says so
        if not ready.done():
            ready.set_result(0)  # boot is not held up by a login
        if notify:
            await broker.send_notice(name)
        return await broker.next_login(name)

    async def _serve_once(
        self, ready: asyncio.Future[int], attempt: LoginAttempt | None
    ) -> None:
        config, broker = self.config, self._broker
        async with AsyncExitStack() as stack:
            auth = broker.provider_for(config, attempt) if broker else None
            session = await open_session(stack, config, auth)
            self._drop()  # a refresh retry's predecessor, held until now
            self._live = _Live(session, asyncio.Event())
            count = self._register_tools(config, await session.list_tools())
            if not ready.done():
                ready.set_result(count)
            if broker is not None:
                broker.connected(config.name, count, attempt)
                self._retrying = False  # the next wall earns its own retry
            logger.info("mcp server %s up with %d tools", config.name, count)
            if broker is not None:
                await broker.logged_out(config.name)  # hold until a logout ends it
                raise NeedsAuth(config.name)
            await asyncio.Event().wait()  # hold the transport open until cancel

    @property
    def connected(self) -> bool:
        """Whether a session with the server is open."""
        return self._live is not None

    def _drop(self) -> None:
        live, self._live = self._live, None
        if live is not None:
            live.gone.set()

    async def call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> str:
        """Run one tool and return its text; failures come back as ``error:`` text.

        Args:
            tool_name: The server's own name for the tool.
            arguments: Arguments to pass to the tool.
            meta: Sent on the request as ``_meta``.

        Returns:
            The tool's text, or an ``error: ...`` string when it cannot be run.
        """
        live = self._live
        if live is None or self._retrying or self._needs_login():
            return self._unavailable()
        text = await _call_tool(live, tool_name, arguments, meta)
        return self._unavailable() if text is None else text

    def _needs_login(self) -> bool:
        broker = self._broker
        return broker is not None and broker.state(self.config.name) == "needs_auth"

    def _unavailable(self) -> str:
        name = self.config.name
        if self._needs_login():
            return f"error: {name} needs login; call server_login"
        return f"error: mcp server '{name}' is not connected"


def _reason(config: ServerConfig, exc: BaseException) -> str:
    """Why a server did not start, without what its config may keep secret."""
    error = leaf(exc)
    text = _masked(config, f"{type(error).__name__}: {error}")
    return " ".join(text.split())[:300]


def _trace(config: ServerConfig, exc: BaseException) -> str:
    """The whole traceback for the log, masked as :func:`_reason` is."""
    return _masked(config, "".join(traceback.format_exception(exc)))


def _masked(config: ServerConfig, text: str) -> str:
    """An error's text masked: its addresses whole, and the config's secrets."""
    text = _ADDRESS.sub(lambda found: mask_url(found[0]), text)
    return mask(text, _secrets(config))


def _secrets(config: ServerConfig) -> set[str]:
    """What the config's headers and env hold, whole and word by word."""
    values = [*(config.headers or {}).values(), *(config.env or {}).values()]
    parts = {part for value in values for part in (str(value), *str(value).split())}
    return {part for part in parts if len(part) >= _SECRET_LENGTH}


async def _call_tool(
    live: _Live,
    tool_name: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> str | None:
    """Return a tool's text, or None if the connection ended before it answered."""
    # A request in flight when its transport dies is never answered (the SDK's
    # session cannot deliver its "connection closed" error from inside the very
    # teardown that raised), so race against ``gone`` or the call waits forever.
    work = asyncio.ensure_future(
        live.session.call_tool(tool_name, arguments, meta=meta)
    )
    watch = asyncio.ensure_future(live.gone.wait())
    try:
        await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        watch.cancel()
        if not work.done():
            work.cancel()
    if not work.done() or work.cancelled():
        return None
    result = work.result()
    text = "\n".join(c.text for c in result.content if isinstance(c, TextContent))
    return f"error: {text}" if result.isError else text
