"""Helpers for the routes that take a JSON object and change something.

A body that is not a JSON object is a 400, and a field of the wrong type too. A
:class:`Refusal` is a change that cannot be made as asked: a 409 with its reason.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

Body = dict[str, Any]


class Refusal(ValueError):
    """A change that can't be made as asked; its text is the reason for the owner."""


async def json_object(request: Request) -> Body:
    """Read a request's JSON object.

    Raises:
        HTTPException: A 400, if the body is anything else.
    """
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "send a JSON object")
    return body


def answering(
    action: Callable[[Body], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    """Turn an action on a JSON object into a route that answers its refusals."""

    async def route(request: Request) -> Response:
        body = await json_object(request)
        try:
            return await action(body)
        except Refusal as error:
            return PlainTextResponse(str(error), status_code=409)

    return route


def string(body: Body, key: str) -> str:
    """Read a text field; "" when it is absent."""
    value = body.get(key, "")
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text")
    return value


def strings(body: Body, key: str) -> list[str]:
    """Read a field that must be a list of texts."""
    value = body.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HTTPException(400, f"{key} must be a list of texts")
    return value
