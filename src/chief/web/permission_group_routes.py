"""Routes behind the Permission groups page; the rules are in ``permission_groups``.

A refusal is a 409 with its reason. A save or delete that must be agreed to first
answers a 200 whose text is the question, and has changed nothing: the page asks the
owner, then sends it again with that text as ``agreed``.
"""

from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.policy import Audience
from chief.web.json_routes import answering, string, strings
from chief.web.permission_groups import PermissionGroups


def build_permission_group_routes(
    groups: PermissionGroups, manager: SessionManager, audience: Audience
) -> list[Route]:
    """Build the routes that show and change the permission groups.

    Args:
        groups: Holds the groups and every rule for changing them.
        manager: Knows the chats.
        audience: Tells whether a chat's surface is the owner's alone.

    Returns:
        The ``GET /permission-groups`` route and the ``POST`` routes below it.
    """

    async def chats() -> dict[str, bool]:
        """Each chat in use, and whether it reaches anyone but the owner."""
        rows = await manager.list_sessions()
        return {
            row["thread"]: not audience(row["channel"], row["thread"]) for row in rows
        }

    async def others() -> list[str]:
        return [thread for thread, shared in (await chats()).items() if shared]

    async def show(request: Request) -> Response:
        return JSONResponse(groups.read(await chats()))

    async def place(body: dict[str, Any]) -> Response:
        above = groups.place(strings(body, "allow"), strings(body, "deny"))
        return JSONResponse({"above": above})

    async def save(body: dict[str, Any]) -> Response:
        was = string(body, "was")
        before = body.get("before") if was else None
        if was and not isinstance(before, dict):
            raise HTTPException(400, "before must be an object")
        shown = before and {
            "allow": strings(before, "allow"),
            "deny": strings(before, "deny"),
            "permissions": before.get("permissions"),
        }
        question = groups.save(
            string(body, "name"),
            was=was,
            before=shown,
            allow=strings(body, "allow"),
            deny=strings(body, "deny"),
            color=string(body, "color"),
            others=await others(),
            agreed=string(body, "agreed"),
        )
        return PlainTextResponse(question or "")

    async def delete(body: dict[str, Any]) -> Response:
        question = groups.delete(
            string(body, "name"),
            string(body, "replacement") or None,
            others=await others(),
            agreed=string(body, "agreed"),
        )
        return PlainTextResponse(question or "")

    async def order(body: dict[str, Any]) -> Response:
        groups.reorder(strings(body, "names"))
        return PlainTextResponse("")

    actions = {"place": place, "save": save, "delete": delete, "order": order}
    return [
        Route("/permission-groups", show, methods=["GET"]),
        *(
            Route(f"/permission-groups/{name}", answering(action), methods=["POST"])
            for name, action in actions.items()
        ),
    ]
