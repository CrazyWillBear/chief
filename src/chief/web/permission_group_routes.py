"""Routes behind the Permission groups page; the rules are in ``permission_groups``.

A refusal is a 409 with its reason. A change that must be agreed to first
answers a 200 whose text is the question, and has changed nothing: the page asks the
owner, then sends it again with that text as ``agreed``.
"""

import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, Protocol

from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.policy import Audience
from chief.squads.changes import HeldSquads
from chief.web.group_moves import Squads, SquadsFirstError
from chief.web.permission_groups import GroupError, PermissionGroups

logger = logging.getLogger(__name__)


def build_permission_group_routes(
    groups: PermissionGroups,
    manager: SessionManager,
    audience: Audience,
    squads: HeldSquads,
) -> list[Route]:
    """Build the routes that show and change the permission groups.

    Args:
        groups: Holds the groups and every rule for changing them.
        manager: Knows the chats.
        audience: Tells whether a chat's surface is the owner's alone.
        squads: The squads, which name the groups their new members start on.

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
        starting = {s.name: s.permission_groups for s in await squads.all()}
        return JSONResponse(groups.read(await chats(), starting))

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
        given = body.get("permissions")
        if given is not None and not isinstance(given, dict):
            raise HTTPException(400, "permissions must be an object")
        change = partial(
            groups.save,
            _string(body, "name"),
            was=was,
            before=shown,
            allow=_strings(body, "allow"),
            deny=_strings(body, "deny"),
            color=_string(body, "color"),
            agreed=_string(body, "agreed"),
            permissions=given,
        )
        return PlainTextResponse(await _with_squads(squads, others, change) or "")

    async def delete(body: dict[str, Any]) -> Response:
        change = partial(
            groups.delete,
            _string(body, "name"),
            _string(body, "replacement") or None,
            agreed=_string(body, "agreed"),
        )
        return PlainTextResponse(await _with_squads(squads, others, change) or "")

    async def order(body: dict[str, Any]) -> Response:
        groups.reorder(_strings(body, "names"))
        return PlainTextResponse("")

    async def new_members(body: dict[str, Any]) -> Response:
        names, agreed = _strings(body, "groups"), _string(body, "agreed")
        return PlainTextResponse(groups.set_new_members(names, agreed=agreed) or "")

    actions = {
        "place": place,
        "save": save,
        "delete": delete,
        "order": order,
        "new-members": new_members,
    }
    return [
        Route("/permission-groups", show, methods=["GET"]),
        *(
            Route(f"/permission-groups/{name}", _answering(action), methods=["POST"])
            for name, action in actions.items()
        ),
    ]


class _Change(Protocol):
    """A save or delete that waits only for the squads and the chats."""

    def __call__(self, *, squads: Squads, others: list[str]) -> str | None: ...


async def _with_squads(
    squads: HeldSquads, others: Callable[[], Awaitable[list[str]]], change: _Change
) -> str | None:
    """Run a change, moving the squads that name its group first.

    Written first, they go back if the rest fails. A crash in between leaves a squad
    on the group's replacement, or on a new name that is no group yet, which refuses
    new members: never on none. ``others`` lists the chats with other people in them,
    read anew for each try, as an agent can make one while this waits.
    """
    async with squads.holding() as held:
        had = {squad.name: squad.permission_groups for squad in held}
        ids = {squad.name: squad.id for squad in held}
        try:
            return change(squads=had, others=await others())
        except SquadsFirstError as first:
            moves = first.moves
        try:
            await squads.start_members_on({ids[name]: moves[name] for name in moves})
        except SQLAlchemyError as error:
            logger.exception("could not move the groups of %s", [*moves])
            raise GroupError(
                "Nothing was changed: the squads that start new members on it "
                "could not be saved."
            ) from error
        saved = False
        try:
            question = change(squads={**had, **moves}, others=await others())
            saved = question is None
            return question
        finally:
            if not saved:
                try:
                    await squads.start_members_on({ids[n]: had[n] for n in moves})
                except SQLAlchemyError:
                    logger.exception("could not put back the groups of %s", [*moves])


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
