"""Routes behind the Settings page's General section.

The tab reads and saves the default model, the default effort and when chats are
shortened. A refused save is a 409 with its reason, and has changed nothing; a save
answers with a warning when what was saved is not what was typed.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.autocompact_command import (
    AutocompactCommand,
    LimitRefused,
    limit_text,
    parse_limit,
)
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
        manager: Holds the live defaults.
        models: Saves the default model and effort.
        limits: Saves when chats are shortened.

    Returns:
        ``GET /general`` and a ``POST`` route per default.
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

    async def save_model(request: Request) -> Response:
        reason, warning = await models.save_model(
            text_of(await request.json(), "model")
        )
        if reason:
            return PlainTextResponse(reason, status_code=409)
        return PlainTextResponse(warning.strip())

    async def save_effort(body: dict[str, Any]) -> str | None:
        return models.save_effort(text_of(body, "effort"))

    async def save_limit(request: Request) -> Response:
        text = text_of(await request.json(), "limit").strip()
        setting = parse_limit(text)
        if text and setting is None:
            return PlainTextResponse(_BAD_LIMIT, status_code=409)
        # No chat is being typed in here, so it must at least work for Main.
        try:
            warning = await limits.save_default(setting, WEB_MAIN, "web", "Main")
        except LimitRefused as error:
            reason = str(error).removeprefix("error: ")
            return PlainTextResponse(reason, status_code=409)
        return PlainTextResponse(warning.strip())

    return [
        Route("/general", show, methods=["GET"]),
        Route("/general/model", save_model, methods=["POST"]),
        Route("/general/effort", _saving(save_effort), methods=["POST"]),
        Route("/general/limit", save_limit, methods=["POST"]),
    ]


def _saving(
    save: Callable[[dict[str, Any]], Awaitable[str | None]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn a save, which returns why it changed nothing, into a route."""

    async def route(request: Request) -> Response:
        reason = await save(await request.json())
        return PlainTextResponse(reason or "", status_code=409 if reason else 200)

    return route
