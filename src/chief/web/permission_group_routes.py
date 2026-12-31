"""Routes behind the Permission groups page; the rules are in ``permission_groups``.

A refusal is a 409 with its reason. A save or delete that must be agreed to first
answers a 200 whose text is the question, and has changed nothing: the page asks the
owner, then sends it again with that text as ``agreed``.
"""

import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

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
from chief.web.request_body import Body, json_object, text_field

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

    async def place(body: Body) -> Response:
        above = groups.place(_strings(body, "allow"), _strings(body, "deny"))
        return JSONResponse({"above": above})

    async def save(body: Body) -> Response:
        was = text_field(body, "was")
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
            text_field(body, "name"),
            was=was,
            before=shown,
            allow=_strings(body, "allow"),
            deny=_strings(body, "deny"),
            color=text_field(body, "color"),
            agreed=text_field(body, "agreed"),
            permissions=given,
        )
        return PlainTextResponse(await _with_squads(squads, others, change) or "")

    async def delete(body: Body) -> Response:
        change = partial(
            groups.delete,
            text_field(body, "name"),
            text_field(body, "replacement") or None,
            agreed=text_field(body, "agreed"),
        )
        return PlainTextResponse(await _with_squads(squads, others, change) or "")

    async def order(body: Body) -> Response:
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
    action: Callable[[Body], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn an action on a JSON object into a route that answers its refusals."""

    async def route(request: Request) -> Response:
        body = await json_object(request)
        try:
            return await action(body)
        except GroupError as error:
            return PlainTextResponse(str(error), status_code=409)

    return route


def _strings(body: Body, key: str) -> list[str]:
    """Read a field that must be a list of texts."""
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HTTPException(400, f"{key} must be a list of texts")
    return value
