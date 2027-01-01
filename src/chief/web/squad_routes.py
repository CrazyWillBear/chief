"""Routes behind the sidebar's squad moves and a chat's proxy setting.

The routes hold no rules: each calls one service method. A refusal is the
service's own text, shown to the owner as a 409. Success is a 200, empty unless a
session lost its proxy by joining a squad, auto mode does not cover a new squad, or a
delete skipped guarded chats: then its text says so.
"""

from collections.abc import Awaitable, Callable, Set
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.approvals import ApprovalBroker, Card
from chief.persistence.squads import Squad
from chief.squads.board import Board
from chief.squads.instructions import has_instructions
from chief.squads.proxies import OFF
from chief.squads.proxy_text import direct_note
from chief.squads.service import SquadService
from chief.squads.temporary import add_for_owner
from chief.squads.text import (
    CARD_WARNING,
    LEADER_FIRST,
    SquadError,
    kept_notice,
    short_name,
    skipped_note,
)

Body = dict[str, Any]


def build_squad_routes(
    squads: SquadService,
    models: Set[str],
    approvals: ApprovalBroker,
    covered: Callable[[str], Awaitable[bool]],
    board: Board,
    known: Callable[[str], Awaitable[bool]],
) -> list[Route]:
    """Build the routes that show and change squads and proxies.

    ``/squads`` also lists the finished sessions, which are in no squad.

    Args:
        squads: Holds every squad and its rules.
        models: The model names a new session may be given.
        approvals: The open cards, counted for each squad's badge.
        covered: Tells whether a package decides a thread's calls in place of
            approval cards.
        board: Says which group chats have posts the owner has not read.
        known: Tells whether a chat is there to be seated.

    Returns:
        The ``/squads`` and ``/proxy`` routes.
    """

    async def listing(request: Request) -> Response:
        cards = approvals.open_cards()
        unread = await board.owner_unread()
        views = [
            _view(squad, cards, squad.id in unread) for squad in await squads.all()
        ]
        finished = [
            {
                "thread": done.thread_key,
                "squad": done.squad,
                "at": done.at,
                "shielded": await squads.shielded(done.thread_key),
                "verified": await squads.verified(done.thread_key),
            }
            for done in await squads.finished_sessions()
        ]
        return JSONResponse(
            {
                "models": sorted(models),
                "squads": views,
                "finished": finished,
                "problems": await squads.drop_problems(),
                **await squads.drop_warnings(),
            }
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
        await squads.set_proxy(text_of(body, "thread"), text_of(body, "proxy") or OFF)

    async def must_exist(body: Body, *fields: str) -> None:
        """Refuse to make anew a chat the page names as there, deleted since.

        A drop and a promotion say ``existing``; other requests may name a chat to
        be made.
        """
        if body.get("existing") is not True:
            return
        for key in (text_of(body, field) for field in fields):
            if key and not await known(key):
                raise SquadError(f"{short_name(key)} is gone, so nothing was changed")

    async def joining(change: Awaitable[object]) -> str:
        """Make a change that may seat a member; say who lost their proxy by it."""
        before = await squads.proxies()
        await change
        return _sentence(direct_note(before, await squads.proxies()))

    async def create(body: Body) -> str:
        await must_exist(body, "leader", "member")
        warning = ""

        async def settled() -> None:
            nonlocal warning
            made = await squads.create(
                None, text_of(body, "leader"), member=text_of(body, "member") or None
            )
            # Settles its auto mode now, as create_led does: its leader may change.
            if not await covered(made.leader):
                warning = CARD_WARNING

        note = await joining(settled())
        return "; ".join(filter(None, (note, warning)))

    async def add(body: Body) -> str:
        await must_exist(body, "session")
        # Before the add: a refusal after it would leave the session in the squad.
        if any(s.leader == text_of(body, "before") for s in await squads.all()):
            raise SquadError(LEADER_FIRST)
        model, effort = _seat(body)
        seat, note = await add_for_owner(
            squads,
            text_of(body, "squad"),
            text_of(body, "session"),
            model=model,
            effort=effort,
            temporary=body.get("temporary") is True,
            message=text_of(body, "message"),
        )
        if before := text_of(body, "before"):
            await squads.place(text_of(body, "squad"), seat.thread_key, before)
        return _sentence(note)

    async def place(body: Body) -> None:
        await squads.place(
            text_of(body, "squad"),
            text_of(body, "session"),
            text_of(body, "before") or None,
        )

    async def remove(body: Body) -> None:
        await squads.remove(text_of(body, "squad"), text_of(body, "session"))

    async def leader(body: Body) -> str:
        await must_exist(body, "session")
        model, effort = _seat(body)
        return await joining(
            squads.set_leader(
                text_of(body, "squad"),
                text_of(body, "session"),
                model=model,
                effort=effort,
                leaving=body.get("leaving") is True,
            )
        )

    async def delete(body: Body) -> str:
        gone = await squads.delete(
            text_of(body, "squad"),
            sessions=body.get("sessions") is True,
            keep_commands=body.get("keep_commands") is True,
            shown=shown_schedules(body),
        )
        skipped = skipped_note(gone.shielded)
        if gone.kept:  # the squad is deleted; these chats stayed, as they were busy
            raise SquadError(kept_notice(gone.kept) + skipped)
        return skipped and f"Deleted the squad{skipped}"

    return [
        Route("/squads", listing, methods=["GET"]),
        Route("/proxy", shown_proxy, methods=["GET"]),
        Route("/proxy", answering(proxy), methods=["POST"]),
        Route("/squads/create", answering(create), methods=["POST"]),
        Route("/squads/add", answering(add), methods=["POST"]),
        Route("/squads/place", answering(place), methods=["POST"]),
        Route("/squads/remove", answering(remove), methods=["POST"]),
        Route("/squads/leader", answering(leader), methods=["POST"]),
        Route("/squads/delete", answering(delete), methods=["POST"]),
    ]


def answering(
    action: Callable[[Body], Awaitable[str | None]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn an action on a JSON body into a route: its text is the reply.

    A :class:`SquadError` from the action is a 409 with its text.
    """

    async def reply(request: Request) -> Response:
        said = await action(await request.json())
        return PlainTextResponse(said or "", status_code=200)

    return refusing(reply)


def refusing(
    handle: Callable[[Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Answer a route's :class:`SquadError` as a 409 with its text."""

    async def route(request: Request) -> Response:
        try:
            return await handle(request)
        except SquadError as error:
            return PlainTextResponse(str(error), status_code=409)

    return route


def _sentence(note: str) -> str:
    """A note made to end a command's reply, as an answer of its own."""
    return note.removeprefix("; ")


def text_of(body: Body, key: str) -> str:
    """Read a string field of a JSON body; empty when it is absent."""
    return str(body.get(key) or "")


def shown_schedules(body: Body) -> dict[str, list[str]] | None:
    """Read what a delete's question listed: each chat's schedule identities.

    Args:
        body: The delete's JSON body.

    Returns:
        None when the body names none, so nothing is checked. What can't be read
        counts as nothing listed, so a chat that has schedules is refused.
    """
    if "schedules" not in body:
        return None
    given = body["schedules"]
    if not isinstance(given, dict):
        return {}
    return {chat: ids for chat, ids in given.items() if isinstance(ids, list)}


def _seat(body: Body) -> tuple[str | None, str | None]:
    """A new session's model and effort; an empty one means the default."""
    return text_of(body, "model") or None, text_of(body, "effort") or None


def _view(squad: Squad, cards: list[Card], unread: bool) -> dict[str, Any]:
    made = [squad.leader] if squad.leader_made else []
    made += [key for key, is_made in squad.members.items() if is_made]
    # A held card waits on the squad's leader; the rest wait on the owner.
    inside = {squad.leader, *squad.members}
    waiting = sum(1 for card in cards if not card.held and card.thread_key in inside)
    return {
        "key": squad.key,  # outlives a rename, so an open page can follow one
        "name": squad.name,
        "leader": squad.leader,
        "members": list(squad.members),
        "made": made,
        "stopped": squad.stopped,
        "members_talk": squad.members_talk,
        "waiting": waiting,
        # With members talk off there is no group chat to read.
        "unread": unread and squad.members_talk,
        "instructions": has_instructions(squad.key),
    }
