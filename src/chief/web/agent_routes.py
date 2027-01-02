"""Routes behind the Settings page's Agents section, over ``agents/<name>.md``.

The folder is read at each request, and a run reads it at its start, so a save needs
no restart. A save changes only the fields the page shows. A file with an error is
edited as its whole text instead. A save or delete names the version of the file the
page loaded, and a file that has changed since is left alone. A refusal is a 409
with its reason.
"""

import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief import frontmatter
from chief.config import ToolProfile
from chief.config.coerce import READONLY
from chief.persistence.instructions_edit import InstructionsError, check_instructions
from chief.private_file import write_private
from chief.subagents import DEFAULT_AGENT
from chief.subagents.definition import (
    AgentDef,
    DefinitionError,
    parse_definition,
    read_definition,
    with_values,
)
from chief.subagents.tool_filter import ToolFilterError, resolve_tool_filter
from chief.tools.nofollow import read_no_link
from chief.web.json_routes import Body, Refusal, answering, string, strings

_NAME_MAX = 60
_GONE = "That agent is gone. Close this and look at the list again."
_CHANGED = (
    "This file changed since you opened it, so nothing was done. Copy what you "
    "typed, close this and open it again."
)
_SEEDED = f"{DEFAULT_AGENT}.md"


def _version(path: Path) -> str:
    """A file's contents as a short mark; "" for one that can't be read."""
    try:
        return hashlib.sha256(read_no_link(path)).hexdigest()
    except OSError:
        return ""


def _locked(path: Path) -> str:
    """Why chief won't write a file, or ""."""
    if path.is_symlink() or not path.is_file():
        return "This is a link or no plain file, so chief only deletes it."
    try:
        path.read_bytes().decode()
    except (OSError, UnicodeDecodeError):
        return "This file can't be read as text, so chief only deletes it."
    return ""


class _Page:
    """What the section shows, and the rules for changing it."""

    def __init__(
        self,
        root: Path,
        profiles: Callable[[], tuple[list[str], str]],
        lists: Callable[[], Mapping[str, ToolProfile]],
    ) -> None:
        self._root = root
        self._profiles = profiles
        self._lists = lists

    def show(self) -> dict[str, Any]:
        profiles, default = self._profiles()
        agents: list[dict[str, Any]] = []
        named: dict[str, str] = {}
        for path in frontmatter.definition_files(self._root):
            agents.append(self._entry(path, named))
        return {
            "agents": agents,
            "groups": [READONLY, *sorted({*self._lists()} - {READONLY})],
            "profiles": profiles,
            "default": default,
        }

    def _entry(self, path: Path, named: dict[str, str]) -> dict[str, Any]:
        """One file as the page shows it, adding its name to ``named``."""
        entry: dict[str, Any] = {
            "file": path.name,
            "version": _version(path),
            "name": path.stem,
            "locked": _locked(path),
        }
        try:
            found = read_definition(path, self._root)
        except DefinitionError as error:
            problem = str(error)
        else:
            # The first file of a name is the one that runs.
            first = named.setdefault(found.name, path.name)
            problem = self._problem(found)
            if first != path.name:
                problem = f"{first} already has the name {found.name}"
            entry |= _fields(found)
        entry["problem"] = problem
        if problem and not entry["locked"]:
            entry["text"] = path.read_text()
        return entry

    def _problem(self, definition: AgentDef) -> str:
        """Why a spawn of this definition would be refused, or ""."""
        if definition.invalid:
            return definition.invalid
        try:
            resolve_tool_filter(
                definition.permission_groups,
                definition.tools,
                definition.deny_tools,
                self._lists(),
            )
        except ToolFilterError as error:
            return str(error)
        return ""

    def _opened(self, body: Body) -> Path:
        """The file a request names, if it still reads as the page was sent it."""
        name = string(body, "file")
        files = frontmatter.definition_files(self._root)
        path = next((f for f in files if f.name == name), None)
        if path is None:
            raise Refusal(_GONE)
        if string(body, "version") != _version(path):
            raise Refusal(_CHANGED)
        return path

    def delete(self, body: Body) -> None:
        path = self._opened(body)
        try:
            path.unlink()
        except OSError as error:
            raise Refusal(f"It could not be deleted: {error}") from error

    def save(self, body: Body) -> None:
        """Write a new agent, the fields of one, or the text of a broken one."""
        path = self._opened(body) if string(body, "file") else None
        if path and (locked := _locked(path)):
            raise Refusal(locked)
        old_text = path.read_text() if path else ""
        old: AgentDef | None = None
        if path:
            try:
                old = parse_definition(old_text, path.stem)
            except DefinitionError:
                pass  # only its whole text can fix it
        if "text" in body:
            text, name = self._whole(body, path)
        else:
            if path and (old is None or self._problem(old)):
                raise Refusal(_CHANGED)
            text, name = self._fields_saved(body, old_text, old)
        was = old.name if old else path.stem if path else ""
        if path is None or name != was:
            if path and path.name == _SEEDED:
                raise Refusal(
                    f"{DEFAULT_AGENT} comes with chief, so it keeps its name."
                )
            self._check_name(name, path)
        self._store(path, self._root / f"{name}.md", text, renamed=name != was)

    def _whole(self, body: Body, path: Path | None) -> tuple[str, str]:
        """A broken file's new text, checked, and the name it declares."""
        if path is None:
            raise Refusal(_GONE)
        text = string(body, "text").replace("\r\n", "\n")
        try:
            found = parse_definition(text, path.stem)
        except DefinitionError as error:
            raise Refusal(f"It still can't be read: {error}") from error
        if problem := self._problem(found):
            raise Refusal(f"It still has an error: {problem}")
        if found.name in self._declared(path):
            raise Refusal(f"There is already an agent called {found.name}.")
        return text, found.name

    def _fields_saved(
        self, body: Body, old_text: str, old: AgentDef | None
    ) -> tuple[str, str]:
        """The file with the page's fields, changing only those that differ."""
        name = string(body, "name").strip()
        description = string(body, "description").strip()
        instructions = string(body, "instructions").replace("\r\n", "\n").strip()
        groups, model = strings(body, "groups"), string(body, "model")
        changes: dict[str, object] = {}
        if old is None or name != old.name:
            changes["name"] = name
        if description != (old.description if old else ""):
            changes["description"] = description or None
        if groups != list(old.permission_groups if old else ()):
            known = {READONLY, *self._lists()}
            if unknown := [g for g in groups if g not in known]:
                raise Refusal(f"There is no permission group {unknown[0]}.")
            changes |= {"permission_groups": groups or None, "tool_profile": None}
        if model != ((old.model if old else None) or ""):
            if model and model not in self._profiles()[0]:
                raise Refusal(f"There is no profile called {model}.")
            changes["model"] = model or None
        before = old.system_prompt if old else ""
        if instructions != before:
            try:
                check_instructions(instructions, before)
            except InstructionsError as error:
                raise Refusal(f"Nothing was saved: {error}.") from error
        new = with_values(
            old_text or "---\n---\n",
            changes,
            instructions if instructions != before else None,
        )
        if new is None:
            raise Refusal(
                "Chief can't change this file without changing something else in "
                "it. Edit it by hand."
            )
        return new, name

    def _declared(self, but: Path | None) -> set[str]:
        """The names the other files declare."""
        names = set()
        for path in frontmatter.definition_files(self._root):
            if path != but:
                try:
                    names.add(read_definition(path, self._root).name)
                except DefinitionError:
                    pass
        return names

    def _check_name(self, name: str, path: Path | None) -> None:
        if not name:
            raise Refusal("Give the agent a name.")
        if (
            len(name) > _NAME_MAX
            or name.startswith(".")
            or not name.isprintable()
            or any(c in name for c in "/\\")
            or name.casefold() == "readme"
        ):
            raise Refusal(
                f"That name can't be a file name. Use up to {_NAME_MAX} characters, "
                "without / or \\, not starting with a dot, and not README."
            )
        files = frontmatter.definition_files(self._root)
        taken = self._declared(path) | {f.stem for f in files if f != path}
        # A Mac's disk takes Helper.md and helper.md for one file.
        if name.casefold() in {other.casefold() for other in taken}:
            raise Refusal(f"There is already an agent called {name}.")

    def _store(
        self, path: Path | None, target: Path, text: str, *, renamed: bool
    ) -> None:
        """Write the text, then move the file if its agent's name changed."""
        try:
            if path is None:
                self._root.mkdir(parents=True, exist_ok=True)
                write_private(target, text.encode(), 0o644, follow_link=False)
                return
            mode = path.stat().st_mode & 0o777
            write_private(path, text.encode(), mode, follow_link=False)
            # Written first: stopped in between, it runs under its new name.
            if renamed:
                path.rename(target)
        except OSError as error:
            raise Refusal(f"It could not be saved: {error}") from error


def _fields(definition: AgentDef) -> dict[str, Any]:
    """A definition's values: those the page edits, and those it only names."""
    extra = {
        "tools": list(definition.tools),
        "deny_tools": list(definition.deny_tools),
        "effort": definition.effort,
    }
    return {
        "name": definition.name,
        "description": definition.description,
        "instructions": definition.system_prompt,
        "groups": list(definition.permission_groups),
        "model": definition.model or "",
        "extra": {key: value for key, value in extra.items() if value},
    }


def build_agent_routes(
    root: Path,
    profiles: Callable[[], tuple[list[str], str]],
    lists: Callable[[], Mapping[str, ToolProfile]],
) -> list[Route]:
    """Build the routes that show and change the subagent definitions.

    Args:
        root: The agents dir.
        profiles: The model profiles' names, and the default one.
        lists: The permission groups by name.

    Returns:
        The ``GET /agents`` route and the ``POST`` routes below it.
    """
    page = _Page(root, profiles, lists)

    async def show(request: Request) -> Response:
        return JSONResponse(page.show())

    async def save(body: Body) -> Response:
        page.save(body)
        return PlainTextResponse("")

    async def delete(body: Body) -> Response:
        page.delete(body)
        return PlainTextResponse("")

    return [
        Route("/agents", show, methods=["GET"]),
        Route("/agents/save", answering(save), methods=["POST"]),
        Route("/agents/delete", answering(delete), methods=["POST"]),
    ]
