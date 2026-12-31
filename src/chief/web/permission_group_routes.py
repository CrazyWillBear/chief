"""Routes behind the Permission groups page; the rules are in ``permission_groups``.

A refusal is a 409 with its reason. A save or delete that must be agreed to first
answers a 200 whose text is the question, and has changed nothing: the page asks the
owner, then sends it again with that text as ``agreed``.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.policy import Audience
from chief.web.permission_groups import GroupError, PermissionGroups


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
        above = groups.place(_strings(body, "allow"), _strings(body, "deny"))
        return JSONResponse({"above": above})

    async def save(body: dict[str, Any]) -> Response:
        was = _string(body, "was")
        before = body.get("before") if was else None
        if was and not isinstance(before, dict):
            raise HTTPException(400, "before must be an object")
        shown = before and {
            "allow": _strings(before, "allow"),
            "deny": _strings(before, "deny"),
            "permissions": before.get("permissions"),
        }
        question = groups.save(
            _string(body, "name"),
            was=was,
            before=shown,
            allow=_strings(body, "allow"),
            deny=_strings(body, "deny"),
            color=_string(body, "color"),
            others=await others(),
            agreed=_string(body, "agreed"),
        )
        return PlainTextResponse(question or "")

    async def delete(body: dict[str, Any]) -> Response:
        question = groups.delete(
            _string(body, "name"),
            _string(body, "replacement") or None,
            others=await others(),
            agreed=_string(body, "agreed"),
        )
        return PlainTextResponse(question or "")

    async def order(body: dict[str, Any]) -> Response:
        groups.reorder(_strings(body, "names"))
        return PlainTextResponse("")

    actions = {"place": place, "save": save, "delete": delete, "order": order}
    return [
        Route("/permission-groups", show, methods=["GET"]),
        *(
            Route(f"/permission-groups/{name}", _answering(action), methods=["POST"])
            for name, action in actions.items()
        ),
    ]


def _answering(
    action: Callable[[dict[str, Any]], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn an action on a JSON object into a route that answers its refusals."""

    async def route(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        try:
            return await action(body)
        except GroupError as error:
            return PlainTextResponse(str(error), status_code=409)

    return route


def _string(body: dict[str, Any], key: str) -> str:
    """Read a text field; "" when it is absent."""
    value = body.get(key, "")
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text")
    return value


def _strings(body: dict[str, Any], key: str) -> list[str]:
    """Read a field that must be a list of texts."""
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HTTPException(400, f"{key} must be a list of texts")
    return value
