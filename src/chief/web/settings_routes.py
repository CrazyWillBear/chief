"""Routes behind a chat's Tools and rules panel.

They read and set each tool's state, the always-here rules, the ask rules that take
arguments, and the chat's auto mode.

Each tool is On, Ask me each time, or Off. Off is the owner's ``tools`` entry
(``OWNER_HOLDER``); Ask is an ``ask`` rule under the tool's bare name. The reporting
tools are always On and never change here. A chat whose settings cannot be used, has
a tool set, or has a bad tools block shows its tools as they are, and changes none of
them. A change the owner makes here is the owner typing in the chat, so it is recorded
as such.
"""

from collections.abc import Callable, Mapping

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.tool_sets import REPORTING_TOOLS, ToolSets
from chief.mcpclient.manager import mcp_offered
from chief.persistence.session_files import LOCKED_TOOLS, RULE_LISTS

STATES = ("on", "ask", "off")
REPORTS_BACK = "Reports back, so it stays on."
NOT_OFFERED = "Not offered in this chat: its MCP settings leave it out."


def build_settings_routes(
    manager: SessionManager,
    tool_sets: ToolSets,
    tool_names: Callable[[], list[str]],
    tool_servers: Mapping[str, str],
) -> list[Route]:
    """Build the routes that read and set a chat's tools, rules and auto mode.

    Args:
        manager: Knows the chats, and records the owner's changes in them.
        tool_sets: Reads which tools a chat has switched off, and by whom.
        tool_names: Every registered tool name the panel lists.
        tool_servers: The MCP server each MCP tool belongs to, by tool name.

    Returns:
        The ``GET /settings`` route and the ``POST`` routes that change it.
    """
    files = manager.files

    def notices(thread: str) -> list[str]:
        """Say why a chat's tools cannot be changed here, one line each."""
        messages = []
        path = files.settings_path(thread)
        if (reason := files.blocked(thread)) is not None:
            messages.append(
                f"Every call asks until this chat's settings are fixed: {reason}. "
                f"The file is {path}."
            )
        block = files.tools(thread)
        if block is LOCKED_TOOLS:
            messages.append(
                "This chat's tools setting is bad, so only the reporting tools are "
                f"offered. Fix {path} to change its tools here."
            )
        elif block is not None and "set" in block:
            messages.append(
                "This chat uses a tool set, so its tools can't be changed here yet."
            )
        return messages

    def listed(thread: str) -> list[str]:
        """The registered tools, then any the chat names that none registers now."""
        names = tool_names()
        named = [*tool_sets.off(thread), *filter(_is_name, files.rules(thread, "ask"))]
        return [*names, *dict.fromkeys(name for name in named if name not in names)]

    def rows(thread: str) -> list[dict[str, object]]:
        """Each listed tool, with what the chat really does with it."""
        mcp = manager.mcp
        blocked = files.blocked(thread) is not None
        frozen = bool(notices(thread))
        off = tool_sets.off(thread)
        asked = files.rules(thread, "ask")
        out: list[dict[str, object]] = []
        for name in listed(thread):
            fixed = name in REPORTING_TOOLS
            offered = fixed or mcp_offered(
                name,
                opt_in=mcp.opt_in,
                registered=mcp.registered,
                shown=mcp.shown(thread),
                hidden=mcp.hidden(thread),
            )
            if not (offered and tool_sets.admits(thread, name)):
                state = "off"
            elif blocked or name in asked:
                state = "ask"
            else:
                state = "on"
            out.append(
                {
                    "name": name,
                    "group": tool_servers.get(name)
                    or ("MCP tools" if name.startswith("mcp_") else "Built in"),
                    "state": state,
                    "holder": off.get(name),
                    "editable": not (frozen or fixed or not offered),
                    "fixed": fixed,
                    "note": REPORTS_BACK if fixed else None if offered else NOT_OFFERED,
                }
            )
        return out

    async def get_settings(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        return JSONResponse(
            {
                "notices": notices(thread),
                "tools": rows(thread),
                "always_here": list(files.rules(thread, "allow")),
                "ask_rules": [r for r in files.rules(thread, "ask") if not _is_name(r)],
                "auto": files.auto(thread),
                "auto_locked": files.unusable(thread) is not None,
            }
        )

    async def saved(thread: str, change: Callable[[], None]) -> Response:
        """Make the owner's change, which counts as the owner typing in the chat."""
        try:
            change()
        except OSError as error:
            return PlainTextResponse(str(error), status_code=409)
        await manager.mark_owner_typed(thread)
        return PlainTextResponse("", status_code=200)

    async def set_tool(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        tool, state = body.get("tool"), body.get("state")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        row = next((row for row in rows(thread) if row["name"] == tool), None)
        if row is None:
            return PlainTextResponse("unknown tool", status_code=404)
        if state not in STATES:
            return PlainTextResponse("state must be on, ask or off", status_code=400)
        if row["fixed"]:
            return PlainTextResponse(f"{tool} is always on", status_code=400)
        if not row["editable"]:
            return PlainTextResponse("this tool can't be changed here", status_code=409)
        return await saved(thread, lambda: files.set_tool(thread, tool, state))

    async def forget(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        rule, which = str(body.get("rule") or ""), body.get("list")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        if which not in RULE_LISTS:
            return PlainTextResponse("list must be allow or ask", status_code=400)
        return await saved(thread, lambda: files.remove_rule(thread, which, rule))

    async def set_auto_mode(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        auto = body.get("auto")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        if auto is not None and not isinstance(auto, bool):
            return PlainTextResponse(
                "auto must be on, off or the default", status_code=400
            )
        return await saved(thread, lambda: files.set_auto(thread, auto))

    return [
        Route("/settings", get_settings, methods=["GET"]),
        Route("/settings/tool", set_tool, methods=["POST"]),
        Route("/settings/forget", forget, methods=["POST"]),
        Route("/settings/auto", set_auto_mode, methods=["POST"]),
    ]


def _is_name(rule: str) -> bool:
    """Whether an ask rule is a bare tool name, not one with arguments or parts."""
    return "(" not in rule and ":" not in rule
