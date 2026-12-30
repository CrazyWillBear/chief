"""The dashboard's send routes: queue a turn, or interrupt a running one.

The reply body names what became of the message, so the client knows when its
pending bubble resolves: ``queued`` and ``injected`` both stream an ``inbound``
frame once the agent actually takes the text; ``command`` (a slash command,
answered without the text joining a turn verbatim) never does, so the client
settles it itself. Text to a squad's member is refused with a 409. Sent text
never answers an approval card here: the cockpit answers cards by their buttons
(``/approve``). ``/send/now`` turns a message that was ``queued`` into an
``injected`` one.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from chief.adapters.base import OWNER, HandleMessage, Inject, Message, SendNow
from chief.agent.restart_gate import TurnTicket
from chief.persistence.session_files import nameable, tidy_key
from chief.persistence.store import MessageStore
from chief.squads.seats import new_key_problem

# An iMessage group's thread_key is an opaque 32-char hex chat id; a 1:1 key is
# a phone/email handle. Groups have no core send path (imsg only).
_GROUP_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def build_send_routes(
    store: MessageStore,
    default_channel: str,
    handle: HandleMessage,
    inject: Inject,
    send_now: SendNow,
    routable: Callable[[str], bool],
    typing_refusal: Callable[[str], Awaitable[str | None]],
) -> list[Route]:
    """Build the ``POST /send`` and ``POST /send/now`` routes.

    ``interrupt: true`` hands the text to the thread's in-flight turn (seen at
    its next tool boundary); without a running turn, or without the flag, it
    queues as an ordinary turn behind whatever is running.

    Args:
        store: Resolves a thread's owning channel.
        default_channel: Channel for a thread the store does not know.
        handle: Runs a queued message as a turn.
        inject: Offers text to a thread's running turn.
        send_now: Moves a queued message into its thread's running turn.
        routable: Says whether this chief can send on a channel at all.
        typing_refusal: Says why the owner can't type to a thread (a finished
            session); None when they can.

    Returns:
        The two routes.
    """

    async def send(request: Request) -> Response:
        body = await request.json()
        # The client sends the thread's real key; the channel is resolved from
        # the store (the device that owns the thread), never trusted from the
        # client. An unknown thread is a fresh web scratch buffer.
        thread_key = str(body.get("thread") or "")
        if (channel := await store.channel(thread_key)) is None:
            thread_key = tidy_key(thread_key) or "web:main"
            if (channel := await store.channel(thread_key)) is None:
                channel = default_channel
                if problem := new_key_problem(thread_key, channel):
                    return PlainTextResponse(problem, status_code=400)
        if not nameable(thread_key):
            # Its first turn would fail to make the folder, losing the message.
            return PlainTextResponse("that chat's name is too long", status_code=400)
        if channel == "imessage" and _GROUP_RE.match(thread_key):
            # A group's send path is imsg (owner-directed), not the core
            # one-to-one adapter; the cockpit keeps groups view-only.
            return PlainTextResponse(
                "group threads are view-only — send with imsg", status_code=400
            )
        if not routable(channel):
            # No adapter here to carry the reply, so the turn would die unseen.
            return PlainTextResponse(
                f"can't reach {channel} chats from this chief", status_code=409
            )
        text = str(body["text"])
        message = Message(
            channel=channel,
            sender=OWNER,
            thread_key=thread_key,
            text=text,
            from_cockpit=True,
        )
        loop = asyncio.get_running_loop()

        async def run(queued: Message, ticket: TurnTicket | None) -> None:
            # A record handed back from a running turn's inbox ends only once
            # this task runs, and handle re-records the message in the same
            # step; a task cancelled before it runs leaves it for the next boot.
            if ticket is not None:
                ticket.done()
            await handle(queued)

        def queue(queued: Message, ticket: TurnTicket | None = None) -> None:
            loop.create_task(run(queued, ticket))

        if text.startswith("/"):
            queue(message)
            return PlainTextResponse("command", status_code=202)
        if refusal := await typing_refusal(thread_key):
            return PlainTextResponse(refusal, status_code=409)
        if body.get("interrupt") is True and await inject(message, queue):
            return PlainTextResponse("injected", status_code=202)
        queue(message)
        return PlainTextResponse("queued", status_code=202)

    async def now(request: Request) -> Response:
        body = await request.json()
        if send_now(str(body.get("thread", "")), str(body.get("text", ""))):
            return PlainTextResponse("injected", status_code=202)
        return PlainTextResponse("that message is no longer waiting", status_code=409)

    return [
        Route("/send", send, methods=["POST"]),
        Route("/send/now", now, methods=["POST"]),
    ]
