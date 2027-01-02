"""Routes behind a chat's settings panel; what it shows is ``settings_view``.

A change is a ``POST`` that names the chat and is saved at once. A refusal is a 409
with its reason, and so is any change to a finished chat, which can only be read. One
that would let the other people in a chat do more answers a 200 whose text is the
question, and has changed nothing: the page asks the owner, then sends it again with
that text as ``agreed``. A change made here is the owner typing in the chat, so it is
recorded as such.
"""

import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.session import ChatDeletedError
from chief.agent.steering import PERMISSION_WORDS
from chief.agent.tool_sets import ToolSets
from chief.autocompact_command import LimitRefused, parse_limit, set_chat_limit
from chief.permissions import CHOICES, Permissions
from chief.persistence.instructions_edit import (
    InstructionsError,
    replace_instructions,
)
from chief.persistence.session_settings import RULE_LISTS
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.web.chat_names import owner_name
from chief.web.json_routes import Body, json_object, string
from chief.web.settings_view import NO_WALLS, SettingsView
from chief.web.tool_choices import (
    DEFAULT,
    SERVER,
    STATES,
    FixedToolError,
    UnknownToolError,
    settle,
)

MAIN = "web:main"
FINISHED = "this chat is finished, so it can only be read"
DELETED = "this chat was deleted"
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
            thread = string(body, "thread")
            taken = time.monotonic()
            channel = await manager.channel(thread)
            if channel is None:
                return PlainTextResponse("unknown chat", status_code=404)
            if thread in await manager.squads.finished():
                return PlainTextResponse(FINISHED, status_code=409)
            chat = _Chat(thread, channel, view.other_people(channel, thread))
            try:
                # Deleted during the reads above: the change would remake it.
                if manager.deleted_since(thread, taken):
                    raise ChatDeletedError(thread)
                said = await change(chat, body)
            except ChatDeletedError:
                return PlainTextResponse(DELETED, status_code=409)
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
            chosen = owner_name(string(body, "name"))
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        files.set(chat.thread, "name", chosen or None)

    def reach(chat: _Chat) -> Permissions:
        """What the chat may reach now."""
        return tool_sets.permissions(
            chat.thread,
            other_people=chat.other_people,
            cut_off=manager.squads.cut_off(chat.thread),
        )

    async def groups(chat: _Chat, body: Body) -> None:
        add, remove = string(body, "add"), string(body, "remove")
        if bool(add) == bool(remove):
            raise HTTPException(400, "name one permission group to add or remove")
        if add and add not in tool_sets.list_names():
            raise HTTPException(400, "unknown permission group")
        chosen = tool_sets.chosen(chat.thread, other_people=chat.other_people)
        names = [n for n in chosen if n not in (add, remove)] + ([add] if add else [])
        asked = f"the group {remove} taken away"
        back: list[str] = []  # package tools, which come with a chat's first group
        if add:
            if chat.other_people:
                back = tool_sets.package_gains(chat.thread, names)
            gains = view.newly_given(chat.thread, chat.other_people, add)
            given = ", ".join(dict.fromkeys([*gains, *back])) or "no tool"
            asked = f"the group {add}, which newly gives {given}"
        if chat.other_people:
            words = tool_sets.newly_steerable(
                chat.thread, names, tool_sets.lists, tool_names()
            )
            given_back = (view.steers(name, "on") for name in back)
            _ask_first(_steering(chat, [*words, *given_back], asked), body)
        elif view.walled and not files.permissions(chat.thread).internet:
            block = {**(files.tools(chat.thread) or {}), "set": names}
            after = tool_sets.given(block, other_people=False).internet
            if after == "yes" != reach(chat).internet:
                _ask_first(_going_online(chat, asked), body)
        files.set_tools_list(chat.thread, names)

    async def tool(chat: _Chat, body: Body) -> None:
        picks = body.get("tools")
        if not isinstance(picks, dict) or not picks:
            raise HTTPException(400, "tools must name at least one tool and its state")
        if any(state not in (*STATES, DEFAULT) for state in picks.values()):
            raise HTTPException(400, "a state must be on, ask, off or default")
        if view.frozen(chat.thread):
            raise HTTPException(409, "this chat's tools can't be changed here")
        try:
            choices = settle(
                picks,
                view.tools(chat.thread, chat.other_people),
                servers_off=view.services_off(chat.thread),
                switched_on=tool_sets.added(chat.thread),
                asked=files.rules(chat.thread, "ask"),
            )
        except UnknownToolError as error:
            raise HTTPException(404, f"unknown tool: {error}") from error
        except FixedToolError as error:
            raise HTTPException(409, f"{error} can't be changed here") from error
        if chat.other_people:
            words = (view.steers(*pick) for pick in choices.wider.items())
            by_state = {
                state: [name for name, to in choices.wider.items() if to == state]
                for state in dict.fromkeys(choices.wider.values())
            }
            asked = " and ".join(
                f"{', '.join(names)} set to {state.capitalize()}"
                for state, names in by_state.items()
            )
            for pick, state in picks.items():
                if not (pick.startswith(SERVER) and state == "ask"):
                    continue
                server = pick.removeprefix(SERVER)
                if groups := tool_sets.gives_later(chat.thread, server):
                    later = f"Tools {server} gets later come On through"
                    asked += f". {later} {', '.join(groups)}"
            _ask_first(_steering(chat, words, asked), body)
        files.set_tools(chat.thread, choices.places)

    async def permissions(chat: _Chat, body: Body) -> None:
        named = [name for name in CHOICES if name in body]
        if len(named) != 1:
            raise HTTPException(400, f"name one permission: {' or '.join(CHOICES)}")
        name = named[0]
        value = string(body, name)
        if value and value not in CHOICES[name]:
            raise HTTPException(400, f"{name} must be {', '.join(CHOICES[name])}")
        if name == "internet" and not view.walled:
            raise HTTPException(409, NO_WALLS)
        # Asked of a cut-off squad member too: once it leaves, nothing asks again.
        given = tool_sets.given(
            files.tools(chat.thread), other_people=chat.other_people
        ).entries()[name]
        wide, words = PERMISSION_WORDS[name]
        asked = f"{name} set to {value or given}"
        if (value or given) == wide != reach(chat).entries()[name]:
            if chat.other_people:
                _ask_first(_steering(chat, [words], asked), body)
            elif name == "internet":
                _ask_first(_going_online(chat, asked), body)
        # One that is just what the groups give goes on following them.
        follows = value == given and not manager.squads.cut_off(chat.thread)
        files.set_permission(chat.thread, name, None if follows else value or None)

    async def instructions(chat: _Chat, body: Body) -> None:
        replace_instructions(
            files.instructions_path(chat.thread),
            string(body, "text"),
            string(body, "before"),
        )

    def known_model(name: str) -> str:
        return validate_model_name(
            name, aliases=models, default_model=manager.default_model
        )

    async def model(chat: _Chat, body: Body) -> None:
        if not (chosen := string(body, "model").strip()):
            await manager.clear_model(chat.thread, chat.channel)
            return
        await manager.set_model(chat.thread, chat.channel, known_model(chosen))

    async def profile(chat: _Chat, body: Body) -> None:
        """Pick a profile, "" for the default; ``model`` then makes it a one-off."""
        name = string(body, "profile")
        if name and name not in manager.defaults.profiles:
            raise HTTPException(409, f"there is no profile called {name}")
        chosen = body.get("model") and known_model(string(body, "model").strip())
        await manager.pick_profile(chat.thread, chat.channel, name or None)
        if chosen:
            await manager.set_model(chat.thread, chat.channel, chosen)

    async def undo(chat: _Chat, body: Body) -> None:
        """Drop what was changed in the chat, which stays on its profile."""
        await manager.pick_profile(
            chat.thread, chat.channel, files.profile(chat.thread)
        )

    async def effort(chat: _Chat, body: Body) -> None:
        level = string(body, "effort").strip()
        if len(level) > _EFFORT_MAX or len(level.split()) > 1:
            raise HTTPException(400, "write the effort as one word, such as high")
        await manager.set_effort(chat.thread, chat.channel, level or None)

    async def autocompact(chat: _Chat, body: Body) -> str:
        text = string(body, "limit").strip()
        setting = parse_limit(text)
        if text and setting is None:
            raise HTTPException(400, BAD_LIMIT)
        return await set_chat_limit(manager, chat.thread, chat.channel, setting)

    async def compact(chat: _Chat, body: Body) -> str:
        result = await manager.compact(chat.thread)
        if result.status in ("busy", "failed"):
            raise HTTPException(409, result.message)
        return result.message

    async def forget(chat: _Chat, body: Body) -> None:
        which = body.get("list")
        if which not in RULE_LISTS:
            raise HTTPException(400, "list must be allow or ask")
        files.remove_rule(chat.thread, which, string(body, "rule"))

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
        "profile": profile,
        "undo": undo,
        "effort": effort,
        "autocompact": autocompact,
        "compact": compact,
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


def _steering(chat: _Chat, words: Iterable[str | None], asked: str) -> str:
    """The question about what other people could newly do; "" when that is nothing.

    It names the chat and what is asked for, so a yes to it covers nothing else.
    """
    known = list(dict.fromkeys(filter(None, words)))
    if not known:
        return ""
    steer = f"Other people in {chat.thread} could newly steer: {', '.join(known)}."
    return f"{steer} Asked for: {asked}."


def _going_online(chat: _Chat, asked: str) -> str:
    """The question about commands that get the internet without asking."""
    return (
        f"Anything chief can open in {chat.thread} could then be sent out without "
        f"asking you. Asked for: {asked}."
    )


def _ask_first(question: str, body: Body) -> None:
    """Raise a question, unless there is none or it is agreed to."""
    if question and string(body, "agreed") != question:
        raise _Question(question)
