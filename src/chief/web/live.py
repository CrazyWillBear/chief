"""The dashboard's live surface: the SSE stream and the card-answer route.

``/events`` and ``/approve`` share the hub and the approvals broker and belong
together.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from chief.approvals import ApprovalBroker, refusal_text
from chief.card_frame import card_frame
from chief.hub import Frame, ObserverHub

# The client treats a stream silent for longer than this as dead and reconnects
# (``STALE_MS`` in ``stream.js`` must stay well above it).
HEARTBEAT_SECONDS = 15.0


def build_live_routes(
    hub: ObserverHub,
    approvals: ApprovalBroker,
    busy: Callable[[str], bool],
) -> list[Route]:
    """Build the ``/approve`` and ``/events`` routes.

    ``/approve`` answers one card by its number, with an optional deny reason; a
    second, too-late or unknown answer is a no-op reported as 409. ``/events``
    streams hub frames over SSE and replays the thread's open cards to a
    late-joining watcher. A watched thread's stream opens with a ``status`` frame
    saying whether a turn is running, repeated whenever the stream goes quiet.

    Args:
        hub: Fans frames out to watchers.
        approvals: Broker holding the cards awaiting an answer.
        busy: Tells whether a thread has a turn running.

    Returns:
        The two routes.
    """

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
            return {"type": "status", "thread": thread, "busy": running}

        if thread is not None:
            queue.put_nowait(status())
            for card in approvals.pending(thread):
                queue.put_nowait(card_frame(card))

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
            finally:
                hub.drop(queue)

        return StreamingResponse(stream(), media_type="text/event-stream")

    return [
        Route("/approve", approve, methods=["POST"]),
        Route("/events", events),
    ]
