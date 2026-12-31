"""Routes behind the sidebar's own order: reading it, a move, and its undo."""

from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.hub import Frame
from chief.persistence.sidebar import SidebarOrder
from chief.squads.service import SquadService

# Far past any real sidebar and any thread or squad key.
MAX_KEYS = 5000
MAX_KEY_CHARS = 512


def build_order_routes(
    order: SidebarOrder,
    squads: SquadService,
    set_pinned: Callable[[str, bool], Awaitable[bool]],
    known: Callable[[str], Awaitable[bool]],
    broadcast: Callable[[Frame], None],
) -> list[Route]:
    """Build the routes that show and change the sidebar's own order.

    A key is a chat's thread key or a squad's key.

    Args:
        order: Holds the order.
        squads: Names the leader of a squad that moves, whose pin is the squad's.
        set_pinned: Pins or unpins a chat; False for one that isn't saved yet.
        known: Tells whether a chat is there to be moved.
        broadcast: Sends a frame to every open page.

    Returns:
        The ``/order`` routes.
    """

    async def leader_of(key: str) -> str | None:
        leading = (s.leader for s in await squads.all() if s.key == key)
        return next(leading, None)

    async def pin(thread: str, pinned: object) -> bool:
        """Pin as a move asks, None asking nothing; False for an unsaved chat."""
        if not isinstance(pinned, bool):
            return True
        if not await set_pinned(thread, pinned):
            return False
        broadcast({"type": "pin", "thread": thread, "pinned": pinned})
        return True

    async def listing(request: Request) -> Response:
        return JSONResponse(await order.read())

    async def move(request: Request) -> Response:
        body = await request.json()
        key, before, shown = body.get("key"), body.get("before"), body.get("shown")
        if not (_keys(shown) and key in shown):
            return PlainTextResponse(
                "shown must list every key once, with key and before", status_code=400
            )
        if before is not None and before not in shown:
            return PlainTextResponse(
                "the row you dropped it by is gone, so nothing moved", status_code=400
            )
        leader = await leader_of(key)
        if leader is None and not await known(key):
            return PlainTextResponse("that chat is gone", status_code=404)
        if not await pin(leader or key, body.get("pinned")):
            return PlainTextResponse("that chat isn't saved yet", status_code=404)
        # The leader's own place goes along, for when the squad is gone.
        keys = [key] if leader is None else [key, leader]
        was, now = await order.move(keys, before, shown)
        broadcast({"type": "order", "order": now})
        return JSONResponse({"was": was, "now": now})

    async def undo(request: Request) -> Response:
        body = await request.json()
        key, was, now = body.get("key"), body.get("was"), body.get("now")
        if not (_keys(was) and _keys(now) and isinstance(key, str)):
            return PlainTextResponse(
                "was and now must be lists of keys", status_code=400
            )
        if not await order.restore(was, now):
            return PlainTextResponse(
                "the order has changed since, so it was left alone", status_code=409
            )
        broadcast({"type": "order", "order": was})
        if not await pin(await leader_of(key) or key, body.get("pinned")):
            return PlainTextResponse("that chat isn't saved any more", status_code=404)
        return PlainTextResponse("", status_code=200)

    return [
        Route("/order", listing, methods=["GET"]),
        Route("/order", move, methods=["POST"]),
        Route("/order/undo", undo, methods=["POST"]),
    ]


def _keys(value: object) -> bool:
    """Whether a value is a list of different strings, within the caps."""
    return (
        isinstance(value, list)
        and len(value) <= MAX_KEYS
        and all(isinstance(key, str) and len(key) <= MAX_KEY_CHARS for key in value)
        and len(set(value)) == len(value)
    )
