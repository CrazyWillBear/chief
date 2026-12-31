"""MCP server config: one ``mcp_servers`` entry from config.yaml, parsed."""

import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from chief.mcpclient.headers import SAFE_NAME, expand_headers
from chief.tools import matches

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_SECONDS = 30.0
# What an address may carry as a secret: a password and its query.
_USERINFO = re.compile(r"(?<=://)[^/\s]*@")
_QUERY = re.compile(r"(://[^\s'\"?]*\?|\?(?=[^\s'\"]*=))[^\s'\"]+")


@dataclass(frozen=True)
class ServerConfig:
    """One MCP server: exactly one of url (HTTP) or command (stdio).

    ``env`` and ``cwd`` apply to stdio servers only. Environment is opt-in:
    the child gets the SDK's minimal inherited set (``PATH``, `HOME`, etc.)
    plus exactly the keys in ``env`` — never the daemon's full environment —
    so a package can hand a server a credentials path without a wrapper
    script and an operator can audit the grant by reading ``config.yaml``.

    ``headers`` apply to url servers only and arrive here already expanded
    (``${secret:name}`` resolved), so they stay out of ``repr``. ``auth`` is
    ``"oauth"`` for a server that logs in through the broker (url servers only;
    its name becomes a token file name), ``scopes`` what that login asks for.

    ``timeout`` bounds how long ``connect`` waits for this server to become
    ready — a server that resolves or builds dependencies on first launch can
    outrun the default. A server declaring none gets
    ``DEFAULT_CONNECT_TIMEOUT_SECONDS``.

    ``session_context`` opts the server in to learning which chief session is
    calling: each tool call carries ``_meta`` ``chief/thread`` and
    ``chief/channel``, so a server can keep per-session state (one browser tab
    per session). Off by default — thread keys are often phone numbers and are
    never sent to a server that did not ask in ``config.yaml``. (An opted-in
    server's tools cannot take an argument named ``context``.)

    ``include_tools`` / ``exclude_tools`` are fnmatch globs over the server's
    own tool names (``get_portfolio``, not ``mcp_rh_get_portfolio``) that trim
    what registers: a tool must match an include (absent = every tool) and no
    exclude. A filtered tool never registers, so its spec costs no prompt.

    ``opt_in`` hides the server's tools from every session by default: a
    session sees them only once its own ``session action=mcp`` globs list them
    (its Settings.yaml ``mcp.shown``). For one large server that a single thread
    needs, so the rest don't pay for its specs on every call.

    ``needs_desktop`` is for a server that opens windows: on a Mac whose chief runs
    without its desktop it is not started, and calls to its tools say why.
    """

    name: str
    url: str | None = None
    command: tuple[str, ...] | None = None
    env: dict[str, str] | None = None
    cwd: str | None = None
    timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    headers: dict[str, str] | None = field(default=None, repr=False)
    auth: Literal["oauth"] | None = None
    scopes: tuple[str, ...] | None = None
    session_context: bool = False
    include_tools: tuple[str, ...] | None = None
    exclude_tools: tuple[str, ...] = ()
    opt_in: bool = False
    needs_desktop: bool = False

    def tool_enabled(self, tool: str) -> bool:
        """Whether this server's tool passes the include/exclude filters."""
        if self.include_tools is not None and not matches(tool, self.include_tools):
            return False
        return not matches(tool, self.exclude_tools)

    def unmatched_globs(self, tools: list[str]) -> list[str]:
        """Filter globs that match none of ``tools`` (likely typos)."""
        globs = (*(self.include_tools or ()), *self.exclude_tools)
        return [g for g in globs if not any(matches(t, (g,)) for t in tools)]


def tool_prefix(server: str) -> str:
    """What the registered names of a server's tools start with."""
    return f"mcp_{server}_"


def mask(text: str, secrets: Iterable[str] = ()) -> str:
    """``text`` without what may be secret, for whatever is shown, logged or audited.

    Args:
        text: What is about to be said.
        secrets: Values to hide wherever they are.

    Returns:
        The text without them, and without any address's password and query.
    """
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "…")
    return _QUERY.sub(r"\1…", _USERINFO.sub("…@", text))


def server_config_from_entry(name: str, entry: dict[str, Any]) -> ServerConfig | None:
    """Build a ``ServerConfig`` from a ``config.yaml`` entry.

    A malformed ``command``, ``env``, ``timeout``, ``headers``, ``auth``, ``scopes``
    or tool filter is logged and skips only this server, not the whole daemon boot.

    Args:
        name: The server's key under ``mcp_servers``.
        entry: Its raw config mapping.

    Returns:
        The parsed config, or ``None`` when the entry is malformed.
    """
    try:
        timeout = _timeout(entry)
        headers = _headers(entry)
        auth = _auth(name, entry)
        scopes = _string_list(entry, "scopes")
        include = _string_list(entry, "include_tools")
        exclude = _string_list(entry, "exclude_tools") or ()
        command = tuple(entry["command"]) if entry.get("command") else None
        env = dict(entry["env"]) if entry.get("env") else None
    except (TypeError, ValueError) as exc:
        logger.warning("mcp server %r skipped: %s", name, exc)
        return None
    return ServerConfig(
        name=name,
        url=entry.get("url"),
        cwd=entry.get("cwd"),
        timeout=timeout,
        command=command,
        env=env,
        headers=headers,
        auth=auth,
        scopes=scopes,
        # Only a real boolean opts in; anything else stays off (fail closed).
        session_context=entry.get("session_context") is True,
        include_tools=include,
        exclude_tools=exclude,
        opt_in=entry.get("opt_in") is True,
        needs_desktop=entry.get("needs_desktop") is True,
    )


def _timeout(entry: dict[str, Any]) -> float:
    raw = entry.get("timeout")
    if raw is None:
        return DEFAULT_CONNECT_TIMEOUT_SECONDS
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        timeout = -1.0
    # NaN passes every comparison, and inf never times out: refuse both.
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"invalid timeout {raw!r}")
    return timeout


def _headers(entry: dict[str, Any]) -> dict[str, str] | None:
    raw = entry.get("headers")
    if raw is None:
        return None
    if entry.get("command"):
        raise ValueError("headers apply to url servers only")
    if not isinstance(raw, dict) or not all(
        isinstance(key, str) and key.strip() and isinstance(value, str)
        for key, value in raw.items()
    ):
        raise ValueError("headers must map non-empty names to string values")
    return expand_headers(raw) if raw else None


def _auth(name: str, entry: dict[str, Any]) -> Literal["oauth"] | None:
    auth = entry.get("auth")
    if auth is None:
        return None
    if auth != "oauth":
        raise ValueError(f"auth must be 'oauth', got {auth!r}")
    if entry.get("command"):
        raise ValueError("auth applies to url servers only")
    if not SAFE_NAME.fullmatch(name):
        raise ValueError("an oauth server's name may only use letters, digits, - and _")
    return "oauth"


def _string_list(entry: dict[str, Any], key: str) -> tuple[str, ...] | None:
    """``entry[key]`` as a tuple of non-empty strings; ``None`` when absent."""
    raw = entry.get(key)
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in raw
    ):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return tuple(raw)
