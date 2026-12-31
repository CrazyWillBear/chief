"""Reads the JSON object a page's ``POST`` sends; what is wrong with one is a 400."""

from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request

Body = dict[str, Any]


async def json_object(request: Request) -> Body:
    """Read a request's JSON object.

    Args:
        request: The request.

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


def text_field(body: Body, key: str) -> str:
    """Read a text field; "" when it is absent.

    Args:
        body: The request's JSON object.
        key: The field.

    Raises:
        HTTPException: A 400, if the field is not text.
    """
    value = body.get(key, "")
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text")
    return value
