"""The helpers the JSON-object routes share: a body is read, a refusal is a 409."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.routing import Route

from chief.web.json_routes import Refusal, answering, string, strings
from chief.web.permission_groups import GroupError


def _app(action: Callable[[dict[str, Any]], Awaitable[Response]]) -> httpx.AsyncClient:
    app = Starlette(routes=[Route("/", answering(action), methods=["POST"])])
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    )


async def test_a_refusal_answers_409_with_its_reason() -> None:
    async def refuse(body: dict[str, Any]) -> Response:
        raise Refusal("That can't be done.")

    sent = await _app(refuse).post("/", json={})

    assert (sent.status_code, sent.text) == (409, "That can't be done.")


async def test_a_body_that_is_not_a_json_object_is_a_400() -> None:
    async def done(body: dict[str, Any]) -> Response:
        raise AssertionError("not reached")

    assert (await _app(done).post("/", json=[1])).status_code == 400
    assert (await _app(done).post("/", content=b"{")).status_code == 400


def test_a_text_field_is_text_or_absent() -> None:
    assert string({"a": "x"}, "a") == "x"
    assert string({}, "a") == ""
    with pytest.raises(HTTPException) as caught:
        string({"a": 1}, "a")
    assert caught.value.status_code == 400


def test_a_list_field_is_a_list_of_texts() -> None:
    assert strings({"a": ["x", "y"]}, "a") == ["x", "y"]
    for bad in ({}, {"a": "x"}, {"a": ["x", 1]}):
        with pytest.raises(HTTPException) as caught:
            strings(bad, "a")
        assert caught.value.status_code == 400


def test_a_group_refusal_is_a_refusal() -> None:
    assert issubclass(GroupError, Refusal)
