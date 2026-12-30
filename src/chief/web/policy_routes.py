"""Dashboard routes for a thread's stream policy (#265).

The focused buffer reads its resolved policy plus provenance (override vs
channel default), and flips it — the write lands on the session row, so the
very next turn's ``dispatch._run_turn`` (which re-resolves fresh every turn)
streams under it, no restart needed.
"""

import logging
from dataclasses import replace

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.persistence.store import MessageStore
from chief.policy import COARSE, StreamPolicy, partial_base, resolve

logger = logging.getLogger(__name__)


async def readable_override(
    store: MessageStore,
    thread: str,
    channel: str,
    channel_defaults: dict[str, StreamPolicy],
) -> dict[str, object] | None:
    """Read a thread's stream policy override, standing in for a damaged one.

    Args:
        store: Holds the override.
        thread: The thread key.
        channel: The thread's channel.
        channel_defaults: Per-channel default stream policies.

    Returns:
        The stored override, or None without one. One that can't be read gives
        the channel's default with the send guard on, the safer side.
    """
    try:
        override = await store.stream_policy(thread)
        resolve(channel, override, channel_defaults)
    except ValueError as exc:
        logger.warning("could not read the stream policy of %s: %s", thread, exc)
        default = channel_defaults.get(channel, COARSE)
        return replace(default, send_guard=True).to_dict()
    return override


def build_policy_routes(
    store: MessageStore,
    channel_defaults: dict[str, StreamPolicy],
    default_channel: str,
) -> list[Route]:
    """Build the routes that read and set a thread's stream policy.

    Args:
        store: Holds each thread's channel and policy override.
        channel_defaults: Per-channel default stream policies.
        default_channel: Channel for a thread the store does not know, which
            its first message will create there (as ``/send`` does).

    Returns:
        The ``GET`` and ``POST`` ``/policy`` routes.
    """

    async def get_policy(request: Request) -> Response:
        thread = request.query_params.get("thread", "")
        if not thread:
            return JSONResponse({"error": "thread required"}, status_code=400)
        channel = await store.channel(thread) or default_channel
        override = await readable_override(store, thread, channel, channel_defaults)
        default = channel_defaults.get(channel, COARSE)
        return JSONResponse(
            {
                "channel": channel,
                "resolved": resolve(channel, override, channel_defaults).to_dict(),
                "default": default.to_dict(),
                "override": override,
            }
        )

    async def set_policy(request: Request) -> Response:
        body = await request.json()
        thread = str(body.get("thread") or "")
        if not thread:
            return PlainTextResponse("thread required", status_code=400)
        policy = body.get("policy")
        if policy is None:
            # Clear the override — the thread falls back to the channel default.
            await store.set_stream_policy(thread, None)
            return PlainTextResponse("", status_code=200)
        try:
            channel = await store.channel(thread) or ""
            try:
                current = await store.stream_policy(thread)
            except ValueError:
                current = None  # not JSON: the owner is replacing it
            base = partial_base(channel, current, channel_defaults)
            validated = StreamPolicy.from_dict(policy, base).to_dict()
        except ValueError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        await store.set_stream_policy(thread, validated)
        return PlainTextResponse("", status_code=200)

    return [
        Route("/policy", get_policy, methods=["GET"]),
        Route("/policy", set_policy, methods=["POST"]),
    ]
