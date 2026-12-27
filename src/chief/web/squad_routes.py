"""Routes behind the sidebar's squad moves and a chat's proxy setting.

The routes hold no rules: each calls one service method. A refusal is the
service's own text, shown to the owner as a 409. Success is a 200, empty unless a
session lost its proxy by joining a squad: then its text says so.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.persistence.squads import Squad
from chief.squads.proxies import OFF
from chief.squads.proxy_text import direct_note
from chief.squads.service import SquadService
from chief.squads.temporary import add_for_owner
from chief.squads.text import SquadError, kept_notice

Body = dict[str, Any]


def build_squad_routes(squads: SquadService, models: frozenset[str]) -> list[Route]:
    """Build the routes that show and change squads and proxies.

    ``/squads`` also lists the finished sessions, which are in no squad.

    Args:
        squads: Holds every squad and its rules.
        models: The model names a new session may be given.

    Returns:
        The ``/squads`` and ``/proxy`` routes.
    """

    async def listing(request: Request) -> Response:
        views = [_view(squad) for squad in await squads.all()]
        finished = [
            {"thread": done.thread_key, "squad": done.squad, "at": done.at}
            for done in await squads.finished_sessions()
        ]
        return JSONResponse(
            {"models": sorted(models), "squads": views, "finished": finished}
        )

    async def shown_proxy(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        return JSONResponse(
            {
                "proxy": await squads.proxy_of(thread),
                "choices": await squads.proxy_choices(thread),
            }
        )

    async def proxy(body: Body) -> None:
        await squads.set_proxy(_text(body, "thread"), _text(body, "proxy") or OFF)

    async def joining(change: Awaitable[object]) -> str:
        """Make a change that may seat a member; say who lost their proxy by it."""
        before = await squads.proxies()
        await change
        return _sentence(direct_note(before, await squads.proxies()))

    async def create(body: Body) -> str:
        member = _text(body, "member")
        return await joining(squads.create(None, _text(body, "leader"), member=member))

    async def add(body: Body) -> str:
        model, effort = _seat(body)
        _, note = await add_for_owner(
            squads,
            _text(body, "squad"),
            _text(body, "session"),
            model=model,
            effort=effort,
            temporary=body.get("temporary") is True,
            message=_text(body, "message"),
        )
        return _sentence(note)

    async def remove(body: Body) -> None:
        await squads.remove(_text(body, "squad"), _text(body, "session"))

    async def leader(body: Body) -> str:
        model, effort = _seat(body)
        return await joining(
            squads.set_leader(
                _text(body, "squad"),
                _text(body, "session"),
                model=model,
                effort=effort,
                leaving=body.get("leaving") is True,
            )
        )

    async def delete(body: Body) -> None:
        gone = await squads.delete(
            _text(body, "squad"), sessions=body.get("sessions") is True
        )
        if gone.kept:  # the squad is deleted; these chats stayed, as they were busy
            raise SquadError(kept_notice(gone.kept))

    return [
        Route("/squads", listing, methods=["GET"]),
        Route("/proxy", shown_proxy, methods=["GET"]),
        Route("/proxy", _answering(proxy), methods=["POST"]),
        Route("/squads/create", _answering(create), methods=["POST"]),
        Route("/squads/add", _answering(add), methods=["POST"]),
        Route("/squads/remove", _answering(remove), methods=["POST"]),
        Route("/squads/leader", _answering(leader), methods=["POST"]),
        Route("/squads/delete", _answering(delete), methods=["POST"]),
    ]


def _answering(
    action: Callable[[Body], Awaitable[str | None]],
) -> Callable[[Request], Awaitable[Response]]:
    async def route(request: Request) -> Response:
        try:
            said = await action(await request.json())
        except SquadError as error:
            return PlainTextResponse(str(error), status_code=409)
        return PlainTextResponse(said or "", status_code=200)

    return route


def _sentence(note: str) -> str:
    """A note made to end a command's reply, as an answer of its own."""
    return note.removeprefix("; ")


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
