"""Routes behind the sidebar's squad moves: each calls one service method.

The routes hold no rules. A refusal is the service's own text, shown to the
owner as a 409; success is an empty 200, as the other write routes answer.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.persistence.squads import Squad
from chief.squads.service import SquadService
from chief.squads.text import SquadError, kept_notice

Body = dict[str, Any]


def build_squad_routes(squads: SquadService, models: frozenset[str]) -> list[Route]:
    """Build the routes that list squads and make each move the service allows.

    Args:
        squads: Holds every squad and its rules.
        models: The model names a new session may be given.

    Returns:
        The ``/squads`` routes.
    """

    async def listing(request: Request) -> Response:
        views = [_view(squad) for squad in await squads.all()]
        return JSONResponse({"models": sorted(models), "squads": views})

    async def create(body: Body) -> None:
        await squads.create(None, _text(body, "leader"), member=_text(body, "member"))

    async def add(body: Body) -> None:
        model, effort = _seat(body)
        await squads.add(
            _text(body, "squad"), _text(body, "session"), model=model, effort=effort
        )

    async def remove(body: Body) -> None:
        await squads.remove(_text(body, "squad"), _text(body, "session"))

    async def leader(body: Body) -> None:
        model, effort = _seat(body)
        await squads.set_leader(
            _text(body, "squad"),
            _text(body, "session"),
            model=model,
            effort=effort,
            leaving=body.get("leaving") is True,
        )

    async def delete(body: Body) -> None:
        gone = await squads.delete(
            _text(body, "squad"), sessions=body.get("sessions") is True
        )
        if gone.kept:  # the squad is deleted; these chats stayed, as they were busy
            raise SquadError(kept_notice(gone.kept))

    return [
        Route("/squads", listing, methods=["GET"]),
        Route("/squads/create", _answering(create), methods=["POST"]),
        Route("/squads/add", _answering(add), methods=["POST"]),
        Route("/squads/remove", _answering(remove), methods=["POST"]),
        Route("/squads/leader", _answering(leader), methods=["POST"]),
        Route("/squads/delete", _answering(delete), methods=["POST"]),
    ]


def _answering(
    action: Callable[[Body], Awaitable[None]],
) -> Callable[[Request], Awaitable[Response]]:
    async def route(request: Request) -> Response:
        try:
            await action(await request.json())
        except SquadError as error:
            return PlainTextResponse(str(error), status_code=409)
        return PlainTextResponse("", status_code=200)

    return route


def _text(body: Body, key: str) -> str:
    return str(body.get(key) or "")


def _seat(body: Body) -> tuple[str | None, str | None]:
    """A new session's model and effort; an empty one means the default."""
    return _text(body, "model") or None, _text(body, "effort") or None


def _view(squad: Squad) -> dict[str, Any]:
    made = [squad.leader] if squad.leader_made else []
    made += [key for key, is_made in squad.members.items() if is_made]
    return {
        "name": squad.name,
        "leader": squad.leader,
        "members": list(squad.members),
        "made": made,
    }
