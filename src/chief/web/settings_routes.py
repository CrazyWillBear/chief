"""Routes behind a chat's Tools and rules panel.

They read and set each tool's state, the always-here rules, the ask rules that take
arguments, and the chat's auto mode.

Each tool is On, Ask me each time, or Off. Off is the owner's ``tools`` entry
(``OWNER_HOLDER``); Ask is an ``ask`` rule under the tool's bare name. The reporting
tools are always On in the owner's own chat and never change there; in a chat with
other people the list decides them too. A chat whose settings cannot be used, or has a
bad tools block, shows its tools as they are, and changes none of them. A change the
owner makes here is the owner typing in the chat, so it is recorded as such.
"""

from collections.abc import Callable, Mapping
from functools import partial

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.mcp_globs import mcp_offered
from chief.agent.steering import READS_ALL_CHATS, steer_words
from chief.agent.tool_sets import (
    ToolSets,
    always_offered,
)
from chief.config.schema import FULL
from chief.permissions import ChatScope
from chief.persistence.session_files import LOCKED_TOOLS
from chief.persistence.session_settings import RULE_LISTS
from chief.policy import Audience

STATES = ("on", "ask", "off")
REPORTS_BACK = "Reports back, so it stays on."
NOT_OFFERED = "Not offered in this chat: its groups or its MCP settings leave it out."


def _note(fixed: bool, offered: bool) -> str | None:
    """Say why a tool's row reads as it does, if it needs saying."""
    if fixed:
        return REPORTS_BACK
    return None if offered else NOT_OFFERED


def _kept(other_people: bool) -> str:
    """Name what a chat is still offered when its tools setting can't be used."""
    return "nothing is" if other_people else "only the reporting tools are"


def build_settings_routes(
    manager: SessionManager,
    tool_sets: ToolSets,
    tool_names: Callable[[], list[str]],
    tool_servers: Mapping[str, str],
    audience: Audience,
) -> list[Route]:
    """Build the routes that read and set a chat's tools, rules and auto mode.

    Args:
        manager: Knows the chats, and records the owner's changes in them.
        tool_sets: Reads which tools a chat has switched off, and by whom.
        tool_names: Every registered tool name the panel lists.
        tool_servers: The MCP server each MCP tool belongs to, by tool name.
        audience: Tells whether a chat's surface is the owner's alone.

    Returns:
        The ``GET /settings`` route and the ``POST`` routes that change it.
    """
    files = manager.files

    def notices(thread: str, other_people: bool) -> list[str]:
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
                f"This chat's tools setting is bad, so {_kept(other_people)} offered. "
                f"Fix {path} to change its tools here."
            )
        if (reason := files.permissions_problem(thread)) is not None:
            messages.append(
                f"{reason}, so this chat gets the narrowest. Fix {path} to change it."
            )
        return messages

    def list_notices(thread: str, other_people: bool) -> list[str]:
        """Say what the select can't: lists that are skipped, or several of them."""
        skipped = tool_sets.skipped(thread, other_people=other_people)
        chosen = tool_sets.chosen(thread, other_people=other_people)
        effect = "it is skipped"
        if skipped == chosen:
            effect = (
                "nothing is offered"
                if other_people
                else "only the reporting tools and any switched on here are offered"
            )
        messages = [
            f"Permission group '{name}' is not defined, or gives nothing, so {effect}."
            for name in skipped
        ]
        if len(chosen) > 1:
            path = files.settings_path(thread)
            messages.append(
                "This chat has several permission groups, which add up. "
                f"Change them in {path}."
            )
        # The select warns as a group is picked; one it is already on, here: a group
        # can gain tools after that, as ``full`` does when a package is installed.
        if other_people and (words := tool_sets.steerable(chosen)):
            several = len(chosen) > 1
            who = "Together they let" if several else "Its permission group lets"
            messages.append(f"{who} its people steer: {', '.join(words)}.")
        return messages

    def listed(thread: str) -> list[str]:
        """The registered tools, then any the chat names that none registers now."""
        names = tool_names()
        named = [*tool_sets.off(thread), *filter(_is_name, files.rules(thread, "ask"))]
        return [*names, *dict.fromkeys(name for name in named if name not in names)]

    def list_options(thread: str, other_people: bool) -> dict[str, object]:
        """The Permission group select: its options, and the one the chat is on."""
        chosen = tool_sets.chosen(thread, other_people=other_people)
        options: list[dict[str, object]] = []
        if not other_people:
            # Saved as no list, so a chat with others made from this one takes texting.
            options.append({"value": "", "label": _full_label(tool_sets)})
        for name in tool_sets.list_names():
            if name == FULL and not other_people:
                continue
            words = tool_sets.steerable([name])
            label = f"{name} (reads all chats)" if READS_ALL_CHATS in words else name
            option: dict[str, object] = {"value": name, "label": label}
            if other_people and words:
                option["warn"] = words
            options.append(option)
        everything = chosen == [FULL] and not other_people
        current = "" if everything else " and ".join(chosen)
        return {"options": options, "current": current, "several": len(chosen) > 1}

    def permissions(thread: str, other_people: bool) -> dict[str, object]:
        """The chat's own entry, and what counts now, for each permission."""
        chats: dict[str, object] = {
            "set": files.permissions(thread).chats,
            "all": tool_sets.permissions(
                thread,
                other_people=other_people,
                cut_off=manager.squads.cut_off(thread),
            ).chats
            == "all",
        }
        if other_people:
            chats["warn"] = [READS_ALL_CHATS]  # before it is set to all
        return {"chats": chats}

    async def others(thread: str) -> bool:
        """Whether a chat reaches anyone but the owner; unknown counts as others."""
        channel = await manager.channel(thread)
        return channel is None or not audience(channel, thread)

    def rows(thread: str, other_people: bool) -> list[dict[str, object]]:
        """Each listed tool, with what the chat really does with it."""
        mcp = manager.mcp
        blocked = files.blocked(thread) is not None
        frozen = bool(notices(thread, other_people))
        off = tool_sets.off(thread)
        asked = files.rules(thread, "ask")
        out: list[dict[str, object]] = []
        for name in listed(thread):
            fixed = always_offered(name, other_people=other_people)
            offered = fixed or mcp_offered(
                name,
                opt_in=mcp.opt_in,
                registered=mcp.registered,
                shown=mcp.shown(thread),
                hidden=mcp.hidden(thread),
                named=partial(tool_sets.names_tool, thread, other_people=other_people),
            )
            admitted = tool_sets.admits(thread, name, other_people=other_people)
            if not (offered and admitted):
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
                    "note": _note(fixed, offered),
                }
            )
            if other_people and (words := steer_words(name, tool_servers)):
                out[-1]["warn"] = [words]
        return out

    async def get_settings(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        other_people = await others(thread)
        return JSONResponse(
            {
                "notices": notices(thread, other_people)
                + list_notices(thread, other_people),
                "lists": list_options(thread, other_people),
                "tools": rows(thread, other_people),
                "permissions": permissions(thread, other_people),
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

    async def set_list(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        name = body.get("list")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        if name not in ["", *tool_sets.list_names()]:
            return PlainTextResponse("unknown permission group", status_code=400)
        chosen = tool_sets.chosen(thread, other_people=await others(thread))
        if len(chosen) > 1:
            return PlainTextResponse(
                "this chat has several permission groups; change them in its settings "
                "file",
                status_code=409,
            )
        names = [name] if name else []
        return await saved(thread, lambda: tool_sets.set_list(thread, names))

    async def set_tool(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        tool, state = body.get("tool"), body.get("state")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        other_people = await others(thread)
        row = next(
            (row for row in rows(thread, other_people) if row["name"] == tool),
            None,
        )
        if row is None:
            return PlainTextResponse("unknown tool", status_code=404)
        if state not in STATES:
            return PlainTextResponse("state must be on, ask or off", status_code=400)
        if row["fixed"]:
            return PlainTextResponse(f"{tool} is always on", status_code=400)
        if not row["editable"]:
            return PlainTextResponse("this tool can't be changed here", status_code=409)
        return await saved(
            thread,
            lambda: files.set_tool(
                thread,
                tool,
                state,
                extra=other_people or not tool_sets.full_offers(tool),
            ),
        )

    async def set_permissions(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        chats = body.get("chats")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        # A list or a mapping can't be looked up in a dict.
        scopes: dict[str, ChatScope | None] = {"own": "own", "all": "all", "": None}
        if not isinstance(chats, str) or chats not in scopes:
            return PlainTextResponse("chats must be own, all or empty", status_code=400)
        return await saved(
            thread, lambda: files.set_permission(thread, "chats", scopes[chats])
        )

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
        Route("/settings/list", set_list, methods=["POST"]),
        Route("/settings/tool", set_tool, methods=["POST"]),
        Route("/settings/permissions", set_permissions, methods=["POST"]),
        Route("/settings/forget", forget, methods=["POST"]),
        Route("/settings/auto", set_auto_mode, methods=["POST"]),
    ]


def _full_label(tool_sets: ToolSets) -> str:
    """What the select calls ``full`` in an owner's chat."""
    if tool_sets.full_is_everything:
        return "Everything"
    deny = [entry.removeprefix("server:") for entry in tool_sets.lists[FULL].deny]
    return f"full, without {', '.join(deny)}" if deny else FULL


def _is_name(rule: str) -> bool:
    """Whether an ask rule is a bare tool name, not one with arguments or parts."""
    return "(" not in rule and ":" not in rule
