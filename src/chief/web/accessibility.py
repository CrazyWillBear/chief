"""The owner's accessibility settings, which every device they sign in from follows.

A page is sent with them as attributes of its ``<html>``, so it first draws as
chosen; ``app.css`` and ``pointer.js`` read them there.
"""

import json
import logging
from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.private_file import write_private
from chief.web.json_routes import Body, Refusal, answering

logger = logging.getLogger(__name__)

# each setting's choices, the default first
_CHOICES = {
    "motion": ("device", "reduced"),
    "colours": ("standard", "red-green", "blue-yellow", "none"),
}
_HTML = '<html lang="en"'


class Accessibility:
    """Reads and saves the settings, in one file of chief's own."""

    def __init__(self, path: Path) -> None:
        """Keep the settings at ``path``, which need not exist yet."""
        self._path = path

    def read(self) -> dict[str, str]:
        """Return every setting's choice; the default where none usable is saved."""
        try:
            held = json.loads(self._path.read_bytes())
        except FileNotFoundError:
            held = {}
        except (OSError, ValueError):
            logger.warning("could not read %s", self._path, exc_info=True)
            held = {}
        if not isinstance(held, dict):
            held = {}
        return {
            name: held[name] if held.get(name) in choices else choices[0]
            for name, choices in _CHOICES.items()
        }

    def save(self, changes: dict[str, str]) -> None:
        """Save some settings' choices, leaving the others as they are.

        Raises:
            OSError: The file could not be written.
        """
        held = json.dumps({**self.read(), **changes}).encode()
        write_private(self._path, held, 0o600, follow_link=False)

    def mark(self, page: str, *names: str) -> str:
        """Write the choices into a page's ``<html>`` tag.

        Args:
            page: The page's HTML.
            names: The settings to write; all of them when none is named.

        Returns:
            The page with a ``data-<name>`` attribute for each.
        """
        marks = "".join(
            f' data-{name}="{choice}"'
            for name, choice in self.read().items()
            if not names or name in names
        )
        return page.replace(_HTML, _HTML + marks, 1)

    def routes(self) -> list[Route]:
        """Build ``GET /accessibility`` and the ``POST`` that saves a choice."""

        async def show(request: Request) -> Response:
            return JSONResponse(self.read())

        async def save(body: Body) -> Response:
            if not body or any(
                value not in _CHOICES.get(name, ()) for name, value in body.items()
            ):
                raise HTTPException(400, "name a setting and one of its choices")
            try:
                self.save(body)
            except OSError as error:
                logger.exception("could not save %s to %s", body, self._path)
                raise Refusal(f"it was not saved: {error.strerror}") from error
            return PlainTextResponse("")

        return [
            Route("/accessibility", show, methods=["GET"]),
            Route("/accessibility", answering(save), methods=["POST"]),
        ]
