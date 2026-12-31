"""Routes behind the Settings page's General tab, and a chat's line about them.

The tab reads and saves the default model, the default effort and when chats are
shortened. A refused save is a 409 with its reason, and has changed nothing.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.autocompact_command import AutocompactCommand, limit_text, parse_limit
from chief.model_settings import ModelSettings
from chief.owner import WEB_MAIN
from chief.provider.sampling import DEFAULT
from chief.web.squad_routes import text_of

_BAD_LIMIT = "Use an amount like 100k or 1m tokens, or 40% of the window."


def build_general_routes(
    manager: SessionManager, models: ModelSettings, limits: AutocompactCommand
) -> list[Route]:
    """Build the routes that read and save the defaults.

    Args:
        manager: Holds the live defaults and knows the chats.
        models: Saves the default model and effort.
        limits: Saves when chats are shortened.

    Returns:
        ``GET /general``, ``GET /general/chat`` and a ``POST`` route per default.
    """

    async def show(request: Request) -> Response:
        followers = await models.followers()
        model, effort = manager.default_model, manager.defaults.effort
        now, source = models.effort(None, model)
        return JSONResponse(
            {
                "chats": followers.chats,
                "model": {
                    "value": model,
                    "known": sorted(models.names | {model}),
                    "followers": followers.model,
                },
                "effort": {
                    "value": effort or DEFAULT,
                    "now": now,
                    "source": source,
                    "sent": models.takes_effort(model),
                    "followers": followers.effort,
                },
                "limit": await limit(),
            }
        )

    async def limit() -> dict[str, Any] | None:
        """The default limit, and what applies without one; None if none can apply."""
        if (compactor := manager.compactor) is None:
            return None
        own, chats = await limits.own_count()
        setting, unset = compactor.default_limit, compactor.unset_limit
        unit = " of the window" if isinstance(unset, float) else " tokens"
        return {
            "value": limit_text(setting) if setting else "",
            "unset": limit_text(unset) + unit,
            "followers": chats - own,
        }

    async def show_chat(request: Request) -> Response:
        """What one chat runs on, and whether it follows the defaults."""
        thread = request.query_params.get("thread", "")
        if await manager.channel(thread) is None:
            return PlainTextResponse("unknown chat", status_code=404)
        # A loaded chat goes by what it holds: a hand edit reaches it later.
        session = manager.peek(thread)
        stored = session.model_override if session else manager.files.model(thread)
        own_model = manager.defaults.own(stored, thread)
        own_effort = session.effort if session else manager.files.effort(thread)
        model = own_model or manager.default_model
        effort, source = models.effort(own_effort, model)
        return JSONResponse(
            {
                "model": model,
                "follows": own_model is None,
                "effort": effort,
                "source": source,
                "sent": models.takes_effort(model),
            }
        )

    async def save_model(body: dict[str, Any]) -> str | None:
        return models.save_model(text_of(body, "model"))

    async def save_effort(body: dict[str, Any]) -> str | None:
        return models.save_effort(text_of(body, "effort"))

    async def save_limit(body: dict[str, Any]) -> str | None:
        text = text_of(body, "limit").strip()
        setting = parse_limit(text)
        if text and setting is None:
            return _BAD_LIMIT
        # No chat is being typed in here, so it must at least work for Main.
        reason = await limits.save_default(setting, WEB_MAIN, "web", "Main")
        return reason and reason.removeprefix("error: ")

    return [
        Route("/general", show, methods=["GET"]),
        Route("/general/chat", show_chat, methods=["GET"]),
        Route("/general/model", _saving(save_model), methods=["POST"]),
        Route("/general/effort", _saving(save_effort), methods=["POST"]),
        Route("/general/limit", _saving(save_limit), methods=["POST"]),
    ]


def _saving(
    save: Callable[[dict[str, Any]], Awaitable[str | None]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn a save, which returns why it changed nothing, into a route."""

    async def route(request: Request) -> Response:
        reason = await save(await request.json())
        return PlainTextResponse(reason or "", status_code=409 if reason else 200)

    return route
