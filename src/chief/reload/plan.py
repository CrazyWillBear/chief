"""What a reload of config.yaml would change, and how its card says so.

The MCP servers, the gate's lists and the settings of :mod:`chief.reload.settings`
(models and providers among them) can change while chief runs. Every other key that
differs from what runs is named as needing a restart.
"""

import json
import logging
import re
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from chief.agent.mcp_hide import tool_list
from chief.config import Config, ConfigError, yaml_position
from chief.config.load import yaml_key
from chief.config.schema import AlwaysScope
from chief.gate_rules import EXA_SERVER
from chief.mcpclient.config import (
    ServerConfig,
    mask,
    mask_url,
    server_config_from_entry,
    tool_prefix,
)
from chief.reload.settings import SETTINGS, setting_lines

logger = logging.getLogger(__name__)

#: The keys a reload applies; any other changed key waits for a restart.
APPLIED = (
    "mcp_servers",
    "gate_never",
    "gate_approved",
    "gate_always_ask",
    "gate_always_scope",
    "typesafe_screen_tools",
    *SETTINGS,
)
# The gate's lists, and what adding a name to each or removing it does.
_LISTS = (
    ("gate_never", "can never run", "can be asked for again"),
    ("gate_approved", "runs without asking", "asks again"),
    ("gate_always_ask", "always asks you", "no longer always asks you"),
    ("typesafe_screen_tools", "results are screened", "results are not screened"),
)


class ReloadRefused(Exception):
    """Why a reload changes nothing at all."""


@dataclass
class Running:
    """What chief runs on now.

    Attributes:
        config: The applied config, with what chief has since changed itself.
        servers: Each configured server's parsed config, a failed one's too.
        failed: Names of those that did not start.
        approved: The live "always allow" rules.
        tools: Gives a server's registered tools.
        needs_walls: Says whether a server's entry runs code the shell could change
            until chief restarts and walls it off.
        chats: Each chat with a model of its own, and that model.
        learned: A read config with what chief has learned that the file doesn't
            say, so that it counts as no change.
    """

    config: Config
    servers: Mapping[str, ServerConfig]
    failed: Sequence[str]
    approved: set[str]
    tools: Callable[[str], list[str]]
    needs_walls: Callable[[Mapping[str, Any]], bool]
    chats: Sequence[tuple[str, str]] = ()
    learned: Callable[[Config], Config] = lambda new: new


@dataclass
class Plan:
    """What one reading of config.yaml would change."""

    data: bytes
    new: Config
    approved: set[str]
    #: The "always allow" rules when this was worked out: only what differs is applied.
    before: set[str]
    #: Connect these and put them in: new and changed servers.
    servers: dict[str, ServerConfig] = field(default_factory=dict)
    #: Failed servers with an unchanged entry, to try again.
    retry: dict[str, ServerConfig] = field(default_factory=dict)
    removed: list[str] = field(default_factory=list)
    #: Server entries a restart is needed for; what runs of them stays.
    held: list[str] = field(default_factory=list)
    #: The settings that change, by Config field.
    settings: set[str] = field(default_factory=set)
    #: New servers needing the desktop, which is closed.
    closed: list[str] = field(default_factory=list)
    #: One line of the card for each change the owner is asked about.
    changes: list[str] = field(default_factory=list)
    #: What waits for a restart.
    restart: list[str] = field(default_factory=list)


def compare(
    running: Running,
    data: bytes,
    new: Config,
    approved: set[str],
    desktop_closed: bool,
) -> Plan:
    """Work out what applying ``new`` would change.

    Args:
        running: What chief runs on now.
        data: The bytes ``new`` was read from.
        new: The config as a start would load it.
        approved: The "always allow" rules a start would have.
        desktop_closed: Whether ``needs_desktop`` servers have nothing to run on.

    Returns:
        The plan.

    Raises:
        ReloadRefused: If a new or changed server entry can't be read, or a changed
            update schedule is no schedule.
    """
    plan = Plan(data, new, approved, set(running.approved))
    plan.restart = [
        yaml_key(f.name)
        for f in fields(Config)
        if f.name not in APPLIED
        and getattr(running.config, f.name) != getattr(new, f.name)
    ]
    _servers(plan, running, desktop_closed)
    _gate(plan, running)
    seen = running.learned(new)
    try:
        plan.changes += setting_lines(running.config, seen, running.chats)
    except ValueError as exc:
        raise ReloadRefused(f"config.yaml is invalid: {unsaid(exc)}") from None
    plan.settings = {
        name
        for name in SETTINGS
        if getattr(running.config, name) != getattr(seen, name)
    }
    for name in plan.retry if plan.changes else ():  # a retry alone raises no card
        if lines := _approved_lines(name, plan):
            plan.changes += [f"try failed MCP server {_quoted(name)} again", *lines]
    plan.changes = [mask(line) for line in plan.changes]
    return plan


def _servers(plan: Plan, running: Running, desktop_closed: bool) -> None:
    old_entries, entries = running.config.mcp_servers, plan.new.mcp_servers
    for name, entry in entries.items():
        old, server = running.servers.get(name), server_config_from_entry(name, entry)
        if server is None:
            if old is None and old_entries.get(name) == entry:
                continue  # as skipped at boot, still
            raise ReloadRefused(
                f"mcp_servers.{_quoted(name)} can't be read; the daemon log says why"
            )
        if desktop_closed and server.needs_desktop:
            if old is None:
                if old_entries.get(name) != entry:
                    plan.closed.append(name)
            else:
                plan.removed.append(name)
                plan.changes.append(
                    f"stop MCP server {_quoted(name)}: it needs chief's desktop, "
                    "which is closed"
                )
        elif server == old and name not in running.failed:
            continue
        elif running.needs_walls(entry):  # a failed one too: its file may be new
            plan.held.append(name)
            plan.restart.append(
                f"mcp_servers.{name} (it only starts with a restart: the shell can "
                "change what it would run)"
            )
        elif server == old:
            plan.retry[name] = server
        elif old is not None and old.auth == server.auth == "oauth":
            plan.held.append(name)
            plan.restart.append(f"mcp_servers.{name} (it signs in)")
        else:
            plan.servers[name] = server
            plan.changes += _server_lines(name, server, old, running, plan)
    for name in dict.fromkeys([*running.servers, *old_entries]):
        if name in entries:
            continue
        plan.removed.append(name)
        tools = running.tools(name)
        offered = f"; its tools go: {tool_list(_quoted(name), tools)}" if tools else ""
        plan.changes.append(f"remove MCP server {_quoted(name)}{offered}")


def _server_lines(
    name: str,
    server: ServerConfig,
    old: ServerConfig | None,
    running: Running,
    plan: Plan,
) -> list[str]:
    """Say on the card what one new or changed server is."""
    entry = plan.new.mcp_servers[name]
    title = f"MCP server {_quoted(name)}"
    if old is None:
        lines = [f"add {title}, {_target(entry)}; its tools show once it connects"]
    else:
        changed = [
            f.name
            for f in fields(ServerConfig)
            if getattr(server, f.name) != getattr(old, f.name)
        ]
        lines = [f"change {title} ({', '.join(changed)}), {_target(entry)}"]
        was_entry = running.config.mcp_servers.get(name, {})
        lines += [
            f"  {key}: {_value(was_entry, key)} -> {_value(entry, key)}"
            for key in changed
            if key not in ("env", "headers")  # their values are secrets
        ]
        if tools := running.tools(name):
            lines.append(f"  it offers now: {tool_list(_quoted(name), tools)}")
    lines += _approved_lines(name, plan)
    if server.session_context and not (old and old.session_context):
        lines.append(
            "  it is told which chat calls it (session_context), which can be a "
            "phone number"
        )
    was = old is not None and old.opt_in
    if server.opt_in and not was:
        lines.append(
            "  it is opt_in: its tools are off everywhere but where a group names it"
        )
    elif was and not server.opt_in:
        lines.append("  it is no longer opt_in: its tools go on where groups allow")
    if name == EXA_SERVER:
        lines.append(f"  a server called {EXA_SERVER} runs its tools without asking")
    return lines


def _approved_lines(name: str, plan: Plan) -> list[str]:
    """Say which "always" answers will count for a server's tools unasked."""
    kept = plan.before & plan.approved  # added ones are lines of their own
    lines = []
    if "*" in kept:
        lines.append('  gate.approved has "*": its tools run without asking')
    if saved := sorted(rule for rule in kept if rule.startswith(tool_prefix(name))):
        rules = ", ".join(map(_quoted, saved))
        lines.append(f'  an earlier "always" still counts for its tools: {rules}')
    return lines


def _value(entry: Mapping[str, Any], key: str) -> str:
    if key == "url" and key in entry:
        return _address(entry[key])
    return json.dumps(entry[key], default=str) if key in entry else "unset"


def _address(url: object) -> str:
    return json.dumps(mask_url(str(url)), ensure_ascii=False)


def _target(entry: Mapping[str, Any]) -> str:
    """What a server runs or reaches, as written; never a secret's value."""
    if command := entry.get("command"):
        text = f"runs {json.dumps(command)}"
    else:
        text = f"at {_address(entry.get('url'))}"
    if cwd := entry.get("cwd"):
        text += f" in {json.dumps(cwd)}"
    for key, label in (("env", "env"), ("headers", "headers")):
        if names := sorted(map(str, entry.get(key) or ())):
            text += f", {label}: {', '.join(map(_quoted, names))}"
    return text


def _gate(plan: Plan, running: Running) -> None:
    old, new = running.config, plan.new
    for name, added, removed in _LISTS:
        before = running.approved if name == "gate_approved" else getattr(old, name)
        after = plan.approved if name == "gate_approved" else getattr(new, name)
        key = yaml_key(name)
        plan.changes += [
            f"{key} adds {_quoted(rule)}: it {added}"
            for rule in sorted({*after} - {*before})
        ]
        plan.changes += [
            f"{key} removes {_quoted(rule)}: it {removed}"
            for rule in sorted({*before} - {*after})
        ]
    scopes, was = new.gate_always_scope, old.gate_always_scope
    plan.changes += [
        f"gate.always_scope for {_quoted(tool)}: "
        f"{_scope(was.get(tool))} -> {_scope(scopes.get(tool))}"
        for tool in sorted({*scopes, *was})
        if scopes.get(tool) != was.get(tool)
    ]


def _scope(scope: AlwaysScope | None) -> str:
    return "unset" if scope is None else json.dumps(asdict(scope))


def _quoted(name: str) -> str:
    """A name from the file, which can't read as the card's own words."""
    return json.dumps(name)


def read_twice(path: Path, load: Callable[[Path], Config]) -> tuple[bytes, Config]:
    """Load config.yaml and keep the bytes it was loaded from.

    Args:
        path: The config file.
        load: Loads it as a start would.

    Returns:
        The bytes and the config.

    Raises:
        ReloadRefused: If it can't be loaded, or changed while being read.
    """
    try:
        data = path.read_bytes()
        config = load(path)
        unchanged = path.read_bytes() == data
    except yaml.MarkedYAMLError as exc:  # its own text quotes the line
        where = yaml_position(exc)
        raise ReloadRefused(f"config.yaml is invalid: a YAML error{where}") from None
    except Exception as exc:
        raise ReloadRefused(f"config.yaml is invalid: {unsaid(exc)}") from exc
    if not unchanged:
        raise ReloadRefused("config.yaml changed while it was read; try again")
    return data, config


def unsaid(error: Exception) -> str:
    """Log an error in full, and say of it what a reply may: no config value.

    Args:
        error: What went wrong.

    Returns:
        The setting it is about, else its type, and where to read why.
    """
    logger.error("reload: %s", mask("".join(traceback.format_exception(error))))
    what = error.rejected if isinstance(error, ConfigError) else ""
    what = what or _setting(str(error)) or type(error).__name__
    return f"{what}; the daemon log says why"


def _setting(text: str) -> str:
    """The setting an error's text starts with, or ""."""
    # Only a known key comes back, so nothing from the file can.
    keys = sorted((yaml_key(f.name) for f in fields(Config)), key=len, reverse=True)
    return next((k for k in keys if re.match(rf"{re.escape(k)}\b", text)), "")
