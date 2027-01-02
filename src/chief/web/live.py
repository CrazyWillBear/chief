"""The dashboard's live surface: the SSE stream, the card-answer and read-mark routes.

``/events``, ``/approve`` and ``/read`` share the hub and belong together: the
last two send their change to every open tab through it.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from chief.approvals import ApprovalBroker, refusal_text
from chief.card_frame import card_frame
from chief.hub import Frame, ObserverHub
from chief.persistence.store import MessageStore
from chief.web.view import has_news

# The client treats a stream silent for longer than this as dead and reconnects
# (``STALE_MS`` in ``stream.js`` must stay well above it).
HEARTBEAT_SECONDS = 15.0


async def mark_chat_read(
    store: MessageStore, hub: ObserverHub, thread: str, at: float
) -> None:
    """Move a chat's read mark forward to ``at``, and tell every open tab.

    Args:
        store: Holds the read marks.
        hub: Sends the ``read`` frame to every observer, when the mark of a chat with
            news moved.
        thread: The chat the owner has read.
        at: Epoch seconds the owner has read up to.
    """
    # Each frame makes every tab refetch its list, so none for a chat with no dot.
    unread = has_news((await store.unseen()).get(thread, []))
    if await store.set_read_to(thread, at) and unread:
        hub.broadcast({"type": "read", "thread": thread})


def build_live_routes(
    hub: ObserverHub,
    approvals: ApprovalBroker,
    busy: Callable[[str], bool],
    turn_id: Callable[[str], str | None],
    store: MessageStore,
    on_open: Callable[[str, asyncio.Queue[Frame]], None] | None = None,
) -> list[Route]:
    """Build the ``/approve``, ``/events`` and ``/read`` routes.

    ``/approve`` answers one card by its number, with an optional deny reason; a
    second, too-late or unknown answer is a no-op reported as 409. ``/events``
    streams hub frames over SSE and replays the thread's open cards to a
    late-joining watcher. A watched thread's stream opens with a ``status`` frame
    saying whether a turn is running, and naming it, repeated whenever the stream
    goes quiet, and is then given to ``on_open`` for what else the page shows of
    the chat. ``/read`` marks the posted thread read up to now.

    Args:
        hub: Fans frames out to watchers.
        approvals: Broker holding the cards awaiting an answer.
        busy: Tells whether a thread has a turn running.
        turn_id: Names a thread's running turn, for ``/stop``.
        store: Holds the read marks ``/read`` moves.
        on_open: Given a watched thread and its stream's queue.

    Returns:
        The three routes.
    """

    async def read(request: Request) -> Response:
        body = await request.json()
        await mark_chat_read(store, hub, str(body.get("thread") or ""), time.time())
        return PlainTextResponse("", status_code=200)

    # First answer wins, whether it lands here or on the origin channel.
    async def approve(request: Request) -> Response:
        body = await request.json()
        card_id = body.get("id")
        answer = str(body.get("answer") or "")
        reason = str(body.get("reason") or "")
        if not isinstance(card_id, int):
            return PlainTextResponse("no pending card", status_code=409)
        if approvals.refuses(card_id):
            return PlainTextResponse(refusal_text(card_id), status_code=409)
        if not approvals.answer(card_id, answer, reason):
            return PlainTextResponse("no pending card", status_code=409)
        return PlainTextResponse("", status_code=200)

    async def events(request: Request) -> Response:
        thread = request.query_params.get("thread") or None
        # A blocked, watched thread must never stall silently (#267 AC4).
        queue = hub.listen(thread)

        def status() -> Frame:
            running = thread is not None and busy(thread)
            named = turn_id(thread) if thread else None
            turn = {"turn": named} if named else {}
            return {"type": "status", "thread": thread, "busy": running, **turn}

        if thread is not None:
            queue.put_nowait(status())
            for card in approvals.pending(thread):
                queue.put_nowait(card_frame(card))
            if on_open is not None:
                on_open(thread, queue)

        async def stream() -> AsyncIterator[str]:
            try:
                while True:
                    try:
                        frame = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                    except TimeoutError:
                        frame = status()
                    if frame.get("type") == "closed":
                        return
                    yield f"data: {json.dumps(frame)}\n\n"
                    # The page reads a tick as "nothing runs", but a queued turn
                    # may have started before the tick went out.
                    if frame.get("type") == "tick" and frame.get("thread") == thread:
                        yield f"data: {json.dumps(status())}\n\n"
            finally:
                hub.drop(queue)

        return StreamingResponse(stream(), media_type="text/event-stream")

    return [
        Route("/approve", approve, methods=["POST"]),
        Route("/events", events),
        Route("/read", read, methods=["POST"]),
    ]
