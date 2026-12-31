"""The classifier settings page's routes: its state, and each change it can ask for."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.audit import AuditLog
from chief.monitors.service import MonitorService
from chief.web.classifier_page import ClassifierPage, Draft
from chief.web.classifier_view import ClassifierView
from chief.web.json_routes import answering, string, strings

_WEEK = timedelta(days=7)


def build_classifier_routes(
    view: ClassifierView,
    page: ClassifierPage,
    audit: AuditLog,
    monitors: MonitorService,
) -> list[Route]:
    """Build the routes that show the classifiers and change them.

    Args:
        view: Reads the page's state from disk.
        page: Checks, audits and applies each change.
        audit: Its classifier runs are the "last answered" column.
        monitors: The watches; a delete removes the ones on the classifier.

    Returns:
        The ``GET /classifiers`` route and the ``POST`` routes below it.
    """

    async def show(request: Request) -> Response:
        since = datetime.now(UTC) - _WEEK
        runs = await asyncio.to_thread(audit.since, "classifier", since)
        watches = await monitors.list_monitors(include_disabled=True)
        return JSONResponse(view.read(runs, watches))

    async def preview(body: dict[str, Any]) -> Response:
        return JSONResponse(page.preview(_draft(body)))

    async def save(body: dict[str, Any]) -> Response:
        return PlainTextResponse(page.save(_draft(body)))

    async def restore(body: dict[str, Any]) -> Response:
        page.restore(string(body, "file"), string(body, "version"))
        return PlainTextResponse("")

    async def keep(body: dict[str, Any]) -> Response:
        page.keep(string(body, "file"), string(body, "version"))
        return PlainTextResponse("")

    async def create(body: dict[str, Any]) -> Response:
        page.create(
            string(body, "name"),
            string(body, "question"),
            strings(body, "answers"),
            string(body, "yes"),
            string(body, "model") or None,
        )
        return PlainTextResponse("")

    async def edit(body: dict[str, Any]) -> Response:
        page.edit(
            string(body, "file"),
            string(body, "version"),
            string(body, "question"),
            strings(body, "answers"),
            string(body, "yes"),
            string(body, "model") or None,
            await monitors.list_monitors(include_disabled=True),
        )
        return PlainTextResponse("")

    async def delete(body: dict[str, Any]) -> Response:
        file, version = string(body, "file"), string(body, "version")
        watches = await monitors.list_monitors(include_disabled=True)
        question = page.delete_question(file, watches)
        if string(body, "agreed") != question:
            return PlainTextResponse(question)
        # The version is checked before the watches go, so a refusal leaves them be.
        page.check(file, version)
        for watch in page.watches_on(file, watches):
            await monitors.delete(watch.id)
        page.delete(file, version, watches)
        return PlainTextResponse("")

    actions: dict[str, Callable[[dict[str, Any]], Awaitable[Response]]] = {
        "preview": preview,
        "save": save,
        "restore": restore,
        "keep": keep,
        "create": create,
        "edit": edit,
        "delete": delete,
    }
    return [
        Route("/classifiers", show, methods=["GET"]),
        *(
            Route(f"/classifiers/{name}", answering(action), methods=["POST"])
            for name, action in actions.items()
        ),
    ]


def _draft(body: dict[str, Any]) -> Draft:
    try:
        return Draft.model_validate(body)
    except ValidationError as error:
        raise HTTPException(
            400, "the change isn't in the form the page sends"
        ) from error
