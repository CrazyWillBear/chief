"""Routes behind a chat's Tools and rules panel.

They read and set each tool's state, the always-here rules, and the chat's auto mode.

Each tool is On, Ask me each time, or Off. Off is the owner's ``tools`` entry
(``OWNER_HOLDER``); Ask is an ``ask`` rule under the tool's bare name. A change
the owner makes here is the owner typing in the chat, so it is recorded as such.
"""

from collections.abc import Callable, Mapping

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.tool_sets import REPORTING_TOOLS, ToolSets
from chief.persistence.session_files import LOCKED_TOOLS, OWNER_HOLDER

STATES = ("on", "ask", "off")


def build_settings_routes(
    manager: SessionManager,
    tool_sets: ToolSets,
    tool_names: Callable[[], list[str]],
) -> list[Route]:
    """Build the routes that read and set a chat's tools, rules and auto mode.

    Args:
        manager: Knows the chats, and records the owner's changes in them.
        tool_sets: Reads which tools a chat has switched off, and by whom.
        tool_names: Every tool name the panel lists.

    Returns:
        The ``GET /settings`` route and the ``POST`` routes that change it.
    """
    files = manager.files

    async def get_settings(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        names = tool_names()
        off: Mapping[str, str | None] = tool_sets.off(thread)
        if files.tools(thread) is LOCKED_TOOLS:
            # A bad tools block leaves the agent only its reporting tools.
            off = {name: None for name in names if name not in REPORTING_TOOLS}
        asked = files.rules(thread, "ask")
        tools = [
            {
                "name": name,
                "state": "off" if name in off else "ask" if name in asked else "on",
                "holder": off.get(name),
            }
            for name in names
        ]
        return JSONResponse(
            {
                "tools": tools,
                "always_here": list(files.rules(thread, "allow")),
                "ask_rules": [rule for rule in asked if rule not in names],
                "auto": files.auto(thread),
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
        if tool not in tool_names():
            return PlainTextResponse("unknown tool", status_code=404)
        if state not in STATES:
            return PlainTextResponse("state must be on, ask or off", status_code=400)

        def change() -> None:
            off = tool_sets.off(thread)
            off.pop(tool, None)
            if state == "off":
                off[tool] = OWNER_HOLDER
            files.set_tools_off(thread, off)
            if state == "ask":
                files.add_rule(thread, "ask", tool)
            else:
                files.remove_rule(thread, "ask", tool)

        return await saved(thread, change)

    async def forget(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        rule = str(body.get("rule") or "")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        return await saved(thread, lambda: files.remove_rule(thread, "allow", rule))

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
