"""OAuth logins for MCP servers: who needs one, how it is asked for, how it ends.

The SDK's ``OAuthClientProvider`` does the protocol — discovery, registration,
PKCE, refresh. This broker is what chief adds around it. A server connects
*passively* on every boot and reconnect: a good token connects, a refreshable
one refreshes, and only a real auth failure — a refresh the token endpoint
refused, a token the server no longer accepts — reaches the redirect step, where
it becomes ``NeedsAuth``. That parks the server (one notice to the owner), after
one retry on a forced refresh when a refresh token is stored. A network error, a
5xx or a 429 is not one: that connection fails the ordinary way and is retried
with the stored login kept. A ``/login`` arms one *interactive* attempt that
sends the owner a link instead and waits, bounded, for the address the browser
ends up on.
"""

import asyncio
import logging
import secrets
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx
from mcp.client.auth import OAuthClientProvider

from chief.audit import AuditLog
from chief.mcpclient.config import ServerConfig
from chief.mcpclient.oauth_flow import LoginFlow, callback_params, new_provider
from chief.mcpclient.oauth_notice import Notices
from chief.mcpclient.oauth_types import (
    FLOW_TTL_SECONDS,
    AuthState,
    LoginAttempt,
    LoginError,
    LoginResult,
    Send,
    ServerAuth,
    Surface,
    leaf,
)
from chief.mcpclient.token_store import FileTokenStorage

logger = logging.getLogger(__name__)

LOGIN_WAIT_SECONDS = 60.0  # how long a /login or a paste waits on the far end
LINK_SENT = "login link sent to the owner"
REPLACED = "replaced by a newer login request"
_UNAVAILABLE = {
    "connected": "{} is already connected",
    "connecting": "{} is still connecting; try again in a moment",
    "disabled": "{} failed to start; check the daemon log, then restart",
}


class OAuthBroker:
    """Tracks each ``auth: oauth`` server's login state and runs its logins."""

    def __init__(
        self,
        *,
        send: Send,
        audit: AuditLog,
        notice_to: Surface,
        redirect_uri: str,
        token_dir: Path,
        notified_path: Path,
        clock: Callable[[], float] = time.monotonic,
        flow_ttl: float = FLOW_TTL_SECONDS,
    ) -> None:
        """Create a broker with no servers registered.

        Args:
            send: Delivers a login link or notice to a surface.
            audit: Log that records each login step.
            notice_to: Surface that gets the "needs a login" notices.
            redirect_uri: Address the browser ends up on after approving.
            token_dir: Directory holding each server's token file.
            notified_path: File remembering which servers' notices were sent.
            clock: Monotonic time source (injectable for tests).
            flow_ttl: Seconds a login link stays valid.
        """
        self._send = send
        self._audit = audit
        self._redirect_uri = redirect_uri
        self._token_dir = token_dir
        self._clock = clock
        self._ttl = flow_ttl
        self._notices = Notices(send, notice_to, notified_path)
        self._servers: dict[str, ServerAuth] = {}

    # -- what the supervisor drives -----------------------------------------

    def register(self, config: ServerConfig) -> None:
        """Start tracking an ``auth: oauth`` server.

        Args:
            config: The server's config.
        """
        self._servers[config.name] = ServerAuth(config)

    def provider_for(
        self, config: ServerConfig, attempt: LoginAttempt | None
    ) -> OAuthClientProvider:
        """Build a fresh SDK provider for one connection attempt.

        Args:
            config: The server being connected.
            attempt: The ``/login`` driving it, or None for a passive boot or
                reconnect.

        Returns:
            A provider bound to the server's token store and login flow.
        """
        record = self._servers[config.name]
        flow = LoginFlow(record, attempt, self._send, self._clock, self._ttl)
        storage = self._storage(record)
        return new_provider(config, storage, flow, self._redirect_uri, self._ttl)

    def needs_login(self, server: str) -> bool:
        """Park ``server`` on a login.

        Args:
            server: Name of the server that hit a login wall.

        Returns:
            True when the owner has not yet been told.
        """
        record = self._servers[server]
        if record.state != "needs_auth":  # a failed login is already parked
            self._audit_best_effort("mcp_auth_needed", server, "no_login")
        record.state = "needs_auth"
        return self._notices.due(server)

    async def send_notice(self, server: str) -> None:
        """Tell the owner ``server`` needs a login, once per wall, best effort.

        Args:
            server: Name of the parked server.
        """
        await self._notices.send(server)

    async def next_login(self, server: str) -> LoginAttempt:
        """Wait until the owner asks to log in to ``server``.

        Args:
            server: Name of the parked server.

        Returns:
            The ``/login`` attempt that woke it.
        """
        record = self._servers[server]
        while True:
            await record.wake.wait()
            record.wake.clear()
            if record.attempt is not None and not record.attempt.done.done():
                return record.attempt

    def connected(self, server: str, count: int, attempt: LoginAttempt | None) -> None:
        """Mark ``server`` up, clear its notice and end the logins that got it here.

        Args:
            server: Name of the connected server.
            count: Number of tools it registered.
            attempt: The ``/login`` the connection was made for, if any.
        """
        record = self._servers[server]
        record.state = "connected"
        record.dropped.clear()
        self._notices.clear(server)
        # ``attempt`` is not always ``record.attempt``: a ``start_login`` that gave up
        # waiting cleared that, and a newer ``/login`` replaced it. End both: the
        # first so a later network blip is not read as its login breaking, the second
        # so its owner, who is still waiting, gets the answer.
        ending = [
            a for a in (attempt, record.attempt) if a is not None and not a.connected
        ]
        record.attempt = None
        plural = "tool" if count == 1 else "tools"
        result = LoginResult(True, f"{server} connected ({count} {plural})")
        for ended in ending:
            ended.connected = True
            ended.finish(result)
        if ending:
            self._audit_best_effort("mcp_auth_complete", server, "connected")

    def disconnected(self, server: str) -> None:
        """Note that a connected ``server`` dropped, not for a login wall.

        Args:
            server: Name of the dropped server.
        """
        if self._servers[server].state == "connected":
            self._servers[server].state = "connecting"

    def force_refresh(self, server: str) -> bool:
        """Make ``server``'s next connection refresh its stored access token.

        Args:
            server: Name of the server.

        Returns:
            False when no refresh token is stored.
        """
        return self._storage(self._servers[server]).force_refresh()

    def disabled(self, server: str) -> None:
        """Mark ``server`` as failed to start and no longer retried.

        Args:
            server: Name of the server.
        """
        self._servers[server].state = "disabled"

    def forget(self, server: str, why: str) -> None:
        """Stop tracking a server that is gone; an open login ends with a reason.

        Its stored tokens stay, for a server that comes back.

        Args:
            server: Name of the server.
            why: The reason, for whoever is logging in.
        """
        record = self._servers.pop(server, None)
        if record is None:
            return
        self._notices.clear(server)
        if record.attempt is not None:
            record.attempt.finish(LoginResult(False, f"login failed: {why}"))
        record.reject_flow(why)

    def login_failed(self, attempt: LoginAttempt, exc: BaseException) -> None:
        """End ``attempt`` with the reason; the server stays parked.

        Args:
            attempt: The ``/login`` that failed.
            exc: Why it failed.
        """
        record = self._servers[attempt.server]
        error = leaf(exc)
        reason = str(error) if isinstance(error, LoginError) else repr(error)
        logger.warning("mcp login for %s failed: %s", attempt.server, reason)
        attempt.finish(LoginResult(False, f"login failed: {reason}"))
        if record.attempt is attempt:
            record.attempt = None
        kind = type(error).__name__
        self._audit_best_effort("mcp_auth_fail", attempt.server, kind)

    async def logged_out(self, server: str) -> None:
        """Wait for ``logout`` to ask the live connection to end.

        Args:
            server: Name of the connected server.
        """
        record = self._servers[server]
        await record.dropped.wait()
        record.dropped.clear()

    # -- what the owner drives ----------------------------------------------

    def state(self, server: str) -> AuthState:
        """Return ``server``'s login state.

        Args:
            server: Name of the server.

        Returns:
            Its state, or ``disabled`` for one this broker does not run.
        """
        record = self._servers.get(server)
        return record.state if record else "disabled"

    def needs_auth(self) -> list[str]:
        """Return the names of servers waiting on a login, sorted."""
        return sorted(n for n, r in self._servers.items() if r.state == "needs_auth")

    async def start_login(self, server: str, surface: Surface) -> str:
        """Send ``surface`` a login link for ``server``, replacing any open one.

        Args:
            server: Name of the server to log in to.
            surface: Where the link is sent.

        Returns:
            Text for the asker: what was sent, or an error.
        """
        record = self._servers.get(server)
        if record is None:
            return _unknown(server)
        if record.state != "needs_auth":
            return _UNAVAILABLE[record.state].format(server)
        self._audit.record("mcp_auth_start", server=server, reason="requested")
        if record.attempt is not None:
            record.attempt.finish(LoginResult(False, f"login failed: {REPLACED}"))
        record.reject_flow(REPLACED)
        loop = asyncio.get_running_loop()
        attempt = LoginAttempt(
            server, surface, loop.create_future(), loop.create_future()
        )
        record.attempt = attempt
        record.wake.set()
        outcomes: set[asyncio.Future[Any]] = {attempt.link, attempt.done}
        await asyncio.wait(
            outcomes, timeout=LOGIN_WAIT_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
        if attempt.done.done():
            return attempt.done.result().message
        if attempt.link.done():
            return LINK_SENT
        record.attempt = None  # a link that turns up late goes nowhere
        return f"error: timed out reaching {server}'s login page; try /login again"

    async def complete_login(
        self, callback_url: str, server: str | None = None
    ) -> LoginResult:
        """Finish a login from the address the owner's browser ended up on.

        Args:
            callback_url: The address the browser ended up on.
            server: Server the owner named, or None to match by the address.

        Returns:
            Whether the login succeeded, and a message for the owner.
        """
        # The link's ``state`` is the only thing that ties an address to a login, so
        # it is matched in constant time against the open links and nothing else is
        # believed: an unknown state completes nothing.
        params = callback_params(callback_url)
        unknown = LoginResult(
            False,
            f"flow expired or not recognized — /login {server or '<server>'} again",
        )
        record = _match(self._servers.values(), params.get("state", ""), server)
        if record is None or record.flow is None or record.attempt is None:
            return unknown
        flow, attempt = record.flow, record.attempt
        record.flow = None  # one answer per link
        if self._clock() - flow.created_at > self._ttl:
            flow.future.set_exception(LoginError("the login link expired"))
            return unknown
        if "error" in params:
            flow.future.set_exception(LoginError(f"login denied ({params['error']})"))
        elif not params.get("code"):
            flow.future.set_exception(
                LoginError("the address has no authorization code")
            )
        else:
            flow.future.set_result((params["code"], params["state"]))
        try:
            return await asyncio.wait_for(
                asyncio.shield(attempt.done), LOGIN_WAIT_SECONDS
            )
        except TimeoutError:
            return LoginResult(False, f"{flow.server} is taking too long to connect")

    async def logout(self, server: str) -> str:
        """Forget ``server``'s login without telling the owner it needs one again.

        Args:
            server: Name of the server to log out of.

        Returns:
            Text for the asker: the outcome, or an error.
        """
        record = self._servers.get(server)
        if record is None:
            return _unknown(server)
        if record.state == "connecting":
            return _UNAVAILABLE["connecting"].format(server)
        storage = self._storage(record)
        await _revoke(storage)
        # The connection this ends can still refresh on its way out (its goodbye is
        # sent through the OAuth client); bump first so that refresh cannot write the
        # login back over the deletion. No await sits between the bump and the delete.
        record.generation += 1
        storage.clear()
        record.reject_flow("logged out")
        if record.state == "connected":
            record.state = "needs_auth"  # calls stop at once; the supervisor follows
            record.dropped.set()
        self._notices.mark(server)
        self._audit.record("mcp_auth_logout", server=server, reason="requested")
        return f"{server} logged out"

    def _audit_best_effort(self, kind: str, server: str, reason: str) -> None:
        """Write an audit record, logging instead of raising on OSError."""
        # The supervisor audits mid-failure and mid-connect, where a log that
        # cannot be written must cost the line, not the supervisor.
        try:
            self._audit.record(kind, server=server, reason=reason)
        except OSError:
            logger.warning("could not audit %s for %s", kind, server, exc_info=True)

    def _storage(self, record: ServerAuth) -> FileTokenStorage:
        """Build a token store that stops writing after a logout."""
        config, generation = record.config, record.generation
        assert config.url is not None
        return FileTokenStorage(
            self._token_dir,
            config.name,
            config.url,
            self._redirect_uri,
            writable=lambda: record.generation == generation,
        )


def _unknown(server: str) -> str:
    return f"error: '{server}' is not an OAuth MCP server"


def _match(
    records: Iterable[ServerAuth], state: str, server: str | None
) -> ServerAuth | None:
    if not state:
        return None
    for record in records:
        flow = record.flow
        if flow is None or server not in (None, record.config.name):
            continue
        if secrets.compare_digest(flow.state.encode(), state.encode()):
            return record
    return None


async def _revoke(storage: FileTokenStorage) -> None:
    """Ask the server to revoke the tokens (RFC 7009); a failure never blocks."""
    endpoint, tokens = storage.revocation_endpoint(), await storage.get_tokens()
    if not endpoint or tokens is None:
        return
    info = await storage.get_client_info()
    hint = "refresh_token" if tokens.refresh_token else "access_token"
    data = {
        "token": tokens.refresh_token or tokens.access_token,
        "token_type_hint": hint,
        "client_id": (info.client_id if info else None) or "",
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(endpoint, data=data)
    except httpx.HTTPError as exc:
        logger.warning("could not revoke at %s: %s", endpoint, exc)
        return
    if response.is_error:
        logger.warning("revoking at %s answered %s", endpoint, response.status_code)
