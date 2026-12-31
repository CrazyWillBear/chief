"""Routes behind a chat's settings panel; what it shows is ``settings_view``.

A change is a ``POST`` that names the chat and is saved at once. A refusal is a 409
with its reason, and so is any change to a finished chat, which can only be read. One
that would let the other people in a chat do more answers a 200 whose text is the
question, and has changed nothing: the page asks the owner, then sends it again with
that text as ``agreed``. A change made here is the owner typing in the chat, so it is
recorded as such.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.steering import PERMISSION_WORDS
from chief.agent.tool_sets import ToolSets
from chief.autocompact_command import LimitRefused, parse_limit, set_chat_limit
from chief.permissions import CHOICES
from chief.persistence.instructions_edit import (
    InstructionsError,
    replace_instructions,
)
from chief.persistence.session_settings import RULE_LISTS
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.web.chat_names import owner_name
from chief.web.request_body import Body, json_object, text_field
from chief.web.settings_view import SettingsView
from chief.web.tool_choices import DEFAULT, STATES, places, widens

MAIN = "web:main"
FINISHED = "this chat is finished, so it can only be read"
BAD_LIMIT = (
    "write it as 100k or 1m tokens, or as 40% of the window; leave it empty for the "
    "default"
)
_EFFORT_MAX = 40
# What can go wrong with a change once it is well formed: the owner is told which.
_REFUSALS = (OSError, InstructionsError, LimitRefused, UnknownModelError)


class _Question(Exception):
    """What the owner must agree to first; nothing has changed."""


@dataclass(frozen=True)
class _Chat:
    """The chat a change is for."""

    thread: str
    channel: str
    other_people: bool


# Makes one change; the text it returns, if any, tells the owner more.
_Change = Callable[[_Chat, Body], Awaitable[str | None]]


def build_settings_routes(
    manager: SessionManager,
    tool_sets: ToolSets,
    view: SettingsView,
    tool_names: Callable[[], list[str]],
    models: frozenset[str],
) -> list[Route]:
    """Build the routes that read and change one chat's settings.

    Args:
        manager: Knows the chats, and records the owner's changes in them.
        tool_sets: The permission groups, and which of them a chat has.
        view: Reads what the panel shows.
        tool_names: Every registered tool's name.
        models: The configured model names a chat may be given.

    Returns:
        The ``GET /settings`` route and the ``POST`` routes that change it.
    """
    files = manager.files

    async def show(request: Request) -> Response:
        shown = await view.read(request.query_params.get("thread", ""))
        if shown is None:
            return PlainTextResponse("unknown chat", status_code=404)
        return JSONResponse(shown)

    def changing(change: _Change) -> Callable[[Request], Awaitable[Response]]:
        """Turn a change of one chat into a route; see the module docstring."""

        async def route(request: Request) -> Response:
            body = await json_object(request)
            thread = text_field(body, "thread")
            channel = await manager.channel(thread)
            if channel is None:
                return PlainTextResponse("unknown chat", status_code=404)
            if thread in await manager.squads.finished():
                return PlainTextResponse(FINISHED, status_code=409)
            chat = _Chat(thread, channel, view.other_people(channel, thread))
            try:
                said = await change(chat, body)
            except _Question as question:
                return PlainTextResponse(str(question))
            except _REFUSALS as error:
                return PlainTextResponse(str(error), status_code=409)
            await manager.mark_owner_typed(thread)
            return PlainTextResponse(said or "")

        return route

    async def name(chat: _Chat, body: Body) -> None:
        if chat.thread == MAIN:
            raise HTTPException(409, "the main chat keeps its name")
        try:
            chosen = owner_name(text_field(body, "name"))
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        files.set(chat.thread, "name", chosen or None)

    async def groups(chat: _Chat, body: Body) -> None:
        add, remove = text_field(body, "add"), text_field(body, "remove")
        if bool(add) == bool(remove):
            raise HTTPException(400, "name one permission group to add or remove")
        if add and add not in tool_sets.list_names():
            raise HTTPException(400, "unknown permission group")
        chosen = tool_sets.chosen(chat.thread, other_people=chat.other_people)
        names = [n for n in chosen if n not in (add, remove)] + ([add] if add else [])
        if chat.other_people:
            words = tool_sets.newly_steerable(
                chat.thread, names, tool_sets.lists, tool_names()
            )
            what = f"the group {remove} taken away"
            if add:
                gains = view.newly_given(chat.thread, chat.other_people, add)
                given = ", ".join(gains) or "no tool"
                what = f"the group {add}, which newly gives {given}"
            _ask_first(chat, words, what, body)
        files.set_tools_list(chat.thread, names)

    async def tool(chat: _Chat, body: Body) -> None:
        named, state = text_field(body, "tool"), text_field(body, "state")
        rows = view.tools(chat.thread, chat.other_people)
        row = next((row for row in rows if row["name"] == named), None)
        if row is None:
            raise HTTPException(404, "unknown tool")
        if state not in (*STATES, DEFAULT):
            raise HTTPException(400, "state must be on, ask, off or default")
        if row["fixed"]:
            raise HTTPException(400, f"{named} is always on")
        if not row["editable"]:
            raise HTTPException(409, "this tool can't be changed here")
        want = row["base"] if state == DEFAULT else state
        if widens(row["state"], want):
            words = [view.steers(named, want)]
            _ask_first(chat, words, f"{named} set to {want.capitalize()}", body)
        entries = places(state, row["base"], sends=row["sends"])
        files.set_tools(chat.thread, {named: entries})

    async def permissions(chat: _Chat, body: Body) -> None:
        named = [name for name in CHOICES if name in body]
        if len(named) != 1:
            raise HTTPException(400, f"name one permission: {' or '.join(CHOICES)}")
        name = named[0]
        value = text_field(body, name)
        if value and value not in CHOICES[name]:
            raise HTTPException(400, f"{name} must be {', '.join(CHOICES[name])}")
        if chat.other_people:
            # Asked of a cut-off squad member too: once it leaves, nothing asks again.
            given = tool_sets.given(files.tools(chat.thread), other_people=True)
            now = tool_sets.permissions(
                chat.thread,
                other_people=True,
                cut_off=manager.squads.cut_off(chat.thread),
            )
            wide, words = PERMISSION_WORDS[name]
            if (value or given.entries()[name]) == wide != now.entries()[name]:
                what = f"{name} set to {value or given.entries()[name]}"
                _ask_first(chat, [words], what, body)
        files.set_permission(chat.thread, name, value or None)

    async def instructions(chat: _Chat, body: Body) -> None:
        replace_instructions(
            files.instructions_path(chat.thread),
            text_field(body, "text"),
            text_field(body, "before"),
        )

    async def model(chat: _Chat, body: Body) -> None:
        if not (chosen := text_field(body, "model").strip()):
            await manager.clear_model(chat.thread, chat.channel)
            return
        known = validate_model_name(
            chosen, aliases=models, default_model=manager.default_model
        )
        await manager.set_model(chat.thread, chat.channel, known)

    async def effort(chat: _Chat, body: Body) -> None:
        level = text_field(body, "effort").strip()
        if len(level) > _EFFORT_MAX or len(level.split()) > 1:
            raise HTTPException(400, "write the effort as one word, such as high")
        await manager.set_effort(chat.thread, chat.channel, level or None)

    async def autocompact(chat: _Chat, body: Body) -> str:
        text = text_field(body, "limit").strip()
        setting = parse_limit(text)
        if text and setting is None:
            raise HTTPException(400, BAD_LIMIT)
        return await set_chat_limit(manager, chat.thread, chat.channel, setting)

    async def forget(chat: _Chat, body: Body) -> None:
        which = body.get("list")
        if which not in RULE_LISTS:
            raise HTTPException(400, "list must be allow or ask")
        files.remove_rule(chat.thread, which, text_field(body, "rule"))

    async def auto(chat: _Chat, body: Body) -> None:
        value = body.get("auto")
        if value is not None and not isinstance(value, bool):
            raise HTTPException(400, "auto must be on, off or the default")
        files.set_auto(chat.thread, value)

    changes: dict[str, _Change] = {
        "name": name,
        "groups": groups,
        "tool": tool,
        "permissions": permissions,
        "instructions": instructions,
        "model": model,
        "effort": effort,
        "autocompact": autocompact,
        "forget": forget,
        "auto": auto,
    }
    return [
        Route("/settings", show, methods=["GET"]),
        *(
            Route(f"/settings/{path}", changing(change), methods=["POST"])
            for path, change in changes.items()
        ),
    ]


def _ask_first(chat: _Chat, words: Sequence[str | None], what: str, body: Body) -> None:
    """Raise the question about what other people could newly do, unless agreed to.

    It names the chat and what is asked for, so a yes to it covers nothing else.
    """
    known = [word for word in words if word]
    if not (chat.other_people and known):
        return
    question = (
        f"Other people in {chat.thread} could newly steer: {', '.join(known)}. "
        f"Asked for: {what}."
    )
    if text_field(body, "agreed") != question:
        raise _Question(question)
