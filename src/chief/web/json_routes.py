"""Helpers for the routes that take a JSON object and change something.

A body that is not a JSON object is a 400, and a field of the wrong type too. A
:class:`Refusal` is a change that cannot be made as asked: a 409 with its reason.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response


class Refusal(ValueError):
    """A change that can't be made as asked; its text is the reason for the owner."""


def answering(
    action: Callable[[dict[str, Any]], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn an action on a JSON object into a route that answers its refusals."""

    async def route(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        try:
            return await action(body)
        except Refusal as error:
            return PlainTextResponse(str(error), status_code=409)

    return route


def string(body: dict[str, Any], key: str) -> str:
    """Read a text field; "" when it is absent."""
    value = body.get(key, "")
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text")
    return value


def strings(body: dict[str, Any], key: str) -> list[str]:
    """Read a field that must be a list of texts."""
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HTTPException(400, f"{key} must be a list of texts")
    return value
