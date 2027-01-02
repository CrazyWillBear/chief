"""Routes behind the Settings page's Soul and global Instructions.

A save carries the text the page was opened with, and is refused with a 409 and its
reason when the file no longer reads that way.
"""

from collections.abc import Callable

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.suggest import PROMPT_FILES, replace_prompt_file
from chief.persistence.instructions_edit import InstructionsError
from chief.persistence.session_files import read_instructions
from chief.web.json_routes import Body, Refusal, answering, string


def build_prompt_file_routes(soul_saved: Callable[[], None]) -> list[Route]:
    """Build the routes that show and save the two files.

    Args:
        soul_saved: Called after each save of Soul.md.

    Returns:
        ``GET /prompt-files``, giving each file's ``text`` and ``problem`` by name,
        and ``POST /prompt-files``, taking ``file``, ``text`` and ``before``.
    """

    async def show(request: Request) -> Response:
        read = {name: read_instructions(path) for name, path in PROMPT_FILES.items()}
        return JSONResponse(
            {n: {"text": text, "problem": bad} for n, (text, bad) in read.items()}
        )

    async def save(body: Body) -> Response:
        name = string(body, "file")
        # A save without its text would empty the file.
        if name not in PROMPT_FILES or not {"text", "before"} <= body.keys():
            raise HTTPException(400, "send file, text and before")
        try:
            replace_prompt_file(
                PROMPT_FILES[name], string(body, "text"), string(body, "before")
            )
        except (InstructionsError, OSError) as error:
            raise Refusal(str(error)) from error
        if name == "soul":
            soul_saved()
        return PlainTextResponse("")

    return [
        Route("/prompt-files", show, methods=["GET"]),
        Route("/prompt-files", answering(save), methods=["POST"]),
    ]
