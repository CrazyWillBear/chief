"""Routes behind the Settings page's Profiles section.

What is shown is what config.yaml has now. A change is written there, then made
live, so one that can't be saved changes nothing. A refusal is a 409 with its
reason; a save answers with a warning when what was saved is not what was typed. A
delete answers with a question first, and is sent again with it as ``agreed``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.compaction import limit_tokens
from chief.agent.manager import SessionManager
from chief.autocompact_command import (
    limit_text,
    lowered,
    parse_limit,
    smallest_refusal,
)
from chief.config import (
    ConfigError,
    ProfileSpec,
    edit_model_profiles,
    load_raw,
    name_problem,
    profile_values,
    read_profiles,
    save_default_profile,
)
from chief.model_settings import ModelSettings, apply_profiles
from chief.owner import WEB_MAIN
from chief.profile_renames import finish_renames, note_rename
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT
from chief.subagents import AgentRegistry
from chief.web.json_routes import Body, Refusal, answering, string

logger = logging.getLogger(__name__)

_BAD_LIMIT = "Use an amount like 100k or 1m tokens, or 40% of the window."
_BAD_EFFORT = "an effort is one word, such as low, medium, high, xhigh or max, or off"
_ELSEWHERE = (
    "This profile was changed somewhere else, so nothing was saved. Press Discard "
    "to see it as it is now."
)
_NAME_LIMIT = 60
_OWN = {"model": "model", "effort": "effort", "autocompact": "shortening size"}


@dataclass(frozen=True)
class _Profiles:
    """The profiles as config.yaml has them, or the live ones if it has none."""

    specs: dict[str, ProfileSpec]
    default: str
    notices: list[str]
    #: Whether the file has them, so an edit has something to change.
    written: bool
    #: Every name the file holds, those of entries that don't work among them.
    entries: frozenset[str] = frozenset()

    def get(self, name: str) -> ProfileSpec:
        if name not in self.specs:
            raise Refusal(f"There is no profile called {name}. Nothing was changed.")
        return self.specs[name]


class _Page:
    """What the section shows, and the rules for changing it."""

    def __init__(
        self,
        manager: SessionManager,
        models: ModelSettings,
        path: Path,
        renames: Path,
        agents: AgentRegistry,
    ) -> None:
        self._manager = manager
        self._agents = agents
        self._models = models
        self._path = path
        self._renames = renames

    def _read(self) -> _Profiles:
        defaults = self._manager.defaults
        try:
            raw = load_raw(self._path)
            specs, default, notices = read_profiles(raw, self._models.names)
        except (ConfigError, yaml.YAMLError, OSError, UnicodeDecodeError) as error:
            problem = f"config.yaml can't be read, so nothing can change: {error}"
            return _Profiles(
                defaults.profiles, defaults.default, [problem], written=False
            )
        block = raw.get("model_profiles")
        entries = frozenset(map(str, block if isinstance(block, Mapping) else ()))
        written = bool(specs)
        if not written:
            specs, default = defaults.profiles, defaults.default
        return _Profiles(specs, default, notices, written, entries)

    async def show(self) -> dict[str, Any]:
        found = self._read()
        chats: dict[str, list[dict[str, Any]]] = {name: [] for name in found.specs}
        files = self._manager.files
        for row in await self._manager.list_sessions():
            thread = row["thread"]
            stored = files.profile(thread)
            values = (files.model(thread), files.effort(thread))
            own = [
                words
                for words, value in zip(
                    _OWN.values(),
                    (*values, files.autocompact(thread)),
                    strict=True,
                )
                if value is not None
            ]
            on = stored if stored in found.specs else found.default
            chats[on].append({"thread": thread, "own": own})
        model = self._manager.default_model
        level, source = self._models.effort(None, model)
        return {
            "default": found.default,
            "notices": found.notices,
            "shortens": self._manager.compactor is not None,
            "models": sorted(
                self._models.names | {spec.model for spec in found.specs.values()}
            ),
            "draft": {
                "model": model,
                "effort_now": level,
                "effort_source": source,
                "effort_sent": self._models.takes_effort(model),
            },
            "profiles": [
                {
                    "name": name,
                    "model": spec.model,
                    "effort": spec.effort or "",
                    "limit": limit_text(spec.autocompact) if spec.autocompact else "",
                    "view": await self._view(
                        spec.model, spec.autocompact or self._unset_limit(found)
                    ),
                    "chats": chats[name],
                }
                for name, spec in found.specs.items()
            ],
        }

    def _unset_limit(self, found: _Profiles, *, cleared: bool = False) -> int | float:
        """What a profile with no limit of its own is shortened at.

        ``cleared`` when the default profile's own limit is being taken away.
        """
        compactor = self._manager.compactor
        own = 0 if cleared else found.specs[found.default].autocompact
        return own or (compactor.unset_limit if compactor else 0)

    async def _view(self, model: str, setting: int | float) -> dict[str, Any]:
        """A model's window, and where ``setting`` shortens a chat on it."""
        view: dict[str, Any] = {"sent": self._models.takes_effort(model)}
        if (compactor := self._manager.compactor) is None:
            return view
        _, limit = await compactor.usage([], model)
        known = await compactor.knows_window(model)
        return view | {
            "window": limit.window if known else None,
            "assumed": limit.window,
            "tokens": min(limit_tokens(setting, limit.window), limit.safe),
            "most": limit.safe,
        }

    async def _held(self, model: str, setting: int | float) -> tuple[int | float, str]:
        """Lower a setting to what ``model`` can take, with the warning."""
        if (compactor := self._manager.compactor) is None or not setting:
            return setting, ""
        _, limit = await compactor.usage([], model)
        known = await compactor.knows_window(model)
        held, warning = lowered(setting, model, limit, known=known)
        return held or 0, warning.strip()

    async def check(self, was: str, model: str, typed: str) -> dict[str, Any]:
        """Say what saving this model and limit would do, and save nothing."""
        setting: int | float = 0
        warning = problem = ""
        if typed.strip():
            if (parsed := parse_limit(typed)) is None:
                problem = _BAD_LIMIT
            else:
                setting, warning = await self._held(model, parsed)
        found = self._read()
        cleared = not typed.strip() and was == found.default
        view = await self._view(
            model, setting or self._unset_limit(found, cleared=cleared)
        )
        return view | {
            "warning": warning,
            "problem": problem,
        }

    async def save(self, body: Body) -> tuple[int, str]:
        """Write a new or changed profile.

        Returns:
            200 and the warning, if any; or 202 and a question to put first,
            with nothing written.
        """
        found = self._read()
        was, name = string(body, "was"), string(body, "name").strip()
        if was:
            shown = was in found.specs and _shown(found.specs[was])
            if shown != body.get("before"):
                raise Refusal(_ELSEWHERE)
        old = found.specs.get(was)
        model = string(body, "model").strip()
        self._check_name(found, name, was, model)
        if old is None or model != old.model:
            try:
                model = validate_model_name(
                    model,
                    aliases=self._models.names,
                    default_model=self._manager.default_model,
                )
            except UnknownModelError as error:
                raise Refusal(str(error)) from error
        words = string(body, "effort").split()
        if len(words) > 1:
            raise Refusal(_BAD_EFFORT)
        effort = words[0] if words and words[0] != DEFAULT else None
        setting, warning = await self._setting(string(body, "limit"), old, model)
        spec = ProfileSpec(model, effort, setting)
        values = profile_values(spec)
        if old is not None:
            kept = profile_values(old)
            values = {k: v for k, v in values.items() if v != kept[k]}
        renamed = (was, name) if was and name != was else None
        files = self._agents.naming_model(was) if renamed else []
        if files:
            question = (
                f"These agent files name {was} and will be changed to {name}: "
                f"{_names(files)}."
            )
            if string(body, "agreed") != question:
                return 202, question
        if renamed:
            self._note(*renamed)
        failed = ""
        # Read again: /model-global may have run during the awaits above.
        takes_default = renamed and was == self._read().default
        try:
            self._write(
                found,
                {was or name: values},
                renamed=renamed,
                default=name if takes_default else None,
                keep_refused=old is not None and effort == old.effort,
            )
        finally:
            # Moves the chats; after a refused write, only forgets the note.
            if renamed:
                failed = await finish_renames(self._manager, self._renames)
        if failed:
            warning += (
                f" The profile was renamed, but not every chat could be saved: "
                f"{failed}. Chief tries again when it next starts."
            )
        for file in files:
            try:
                self._agents.set_model(file, name)
            except OSError as error:
                logger.error("could not rename the profile in %s: %s", file, error)
                warning += f" Change it by hand: {error}."
        return 200, warning.strip()

    def _note(self, old: str, new: str) -> None:
        try:
            note_rename(self._renames, old, new)
        except OSError as error:
            raise Refusal(
                f"The rename couldn't be started, so nothing changed: {error}"
            ) from error

    def _check_name(self, found: _Profiles, name: str, was: str, model: str) -> None:
        if not name:
            raise Refusal("Give the profile a name.")
        if len(name) > _NAME_LIMIT:
            raise Refusal(f"A name can be {_NAME_LIMIT} characters at most.")
        if name != was and name in {*found.specs, *found.entries}:
            raise Refusal(f"There is already a profile called {name}.")
        models = {*self._models.names, model}
        models |= {spec.model for spec in found.specs.values()}
        if problem := name_problem(name, models):
            raise Refusal(f"{name}: {problem}.")

    async def _setting(
        self, typed: str, old: ProfileSpec | None, model: str
    ) -> tuple[int | float, str]:
        """Read the limit to save: checked when new, lowered if the model needs it."""
        typed = typed.strip()
        kept = old.autocompact if old else 0
        changed = typed != (limit_text(kept) if kept else "")
        setting: int | float = kept
        if changed:
            parsed = parse_limit(typed)
            if typed and parsed is None:
                raise Refusal(_BAD_LIMIT)
            setting = parsed or 0
        setting, warning = await self._held(model, setting)
        if changed and setting:
            await self._check_smallest(model, setting)
        return setting, warning

    async def _check_smallest(self, model: str, setting: int | float) -> None:
        # No chat is being typed in here, so it must at least work for Main.
        compactor = self._manager.compactor
        if compactor is None:
            return
        session = await self._manager.get_or_create(WEB_MAIN, "web")
        if (measured := await session.usage()) is None:
            return
        _, limit = await compactor.usage([], model)
        floor = replace(measured[1], window=limit.window)
        if refusal := smallest_refusal(setting, floor, "Main"):
            raise Refusal(refusal.removeprefix("error: "))

    async def make_default(self, name: str) -> None:
        found = self._read()
        spec = found.get(name)
        try:
            save_default_profile(name, spec, (), self._path)
        except (ConfigError, OSError) as error:
            raise Refusal(str(error)) from error
        apply_profiles(self._manager, self._path, keep_refused=True)

    def duplicate(self, name: str) -> str:
        found = self._read()
        found.get(name)
        taken = {*found.specs, *found.entries, *self._models.names}
        copy, count = _copy_name(name, " copy"), 1
        while copy in taken:
            count += 1
            copy = _copy_name(name, f" copy {count}")
        self._write(found, {copy: {}}, copied=name)
        return copy

    async def delete(self, name: str, agreed: str) -> str:
        """Ask first; once agreed, remove the profile and move its chats."""
        found = self._read()
        found.get(name)
        if name == found.default:
            raise Refusal(
                "The default profile can't be deleted. Make another one the "
                "default first."
            )
        files = self._manager.files
        users = [
            row["thread"]
            for row in await self._manager.list_sessions()
            if files.profile(row["thread"]) == name
        ]
        question = "No chat uses it."
        if users:
            question = (
                f"These chats move to the default, {found.default}, and lose the "
                f"values set in them: {', '.join(users)}."
            )
        if named := self._agents.naming_model(name):
            question += (
                " These agent files name it, and will run on the default: "
                f"{_names(named)}."
            )
        if agreed != question:
            return question
        self._write(found, {name: None})
        try:
            await self._manager.move_chats(name, None)
        except OSError as error:
            logger.exception("could not move the chats of profile %s", name)
            raise Refusal(
                f"The profile was deleted, but not every chat on it could be "
                f"moved: {error}. Those run on the default; pick a profile in them."
            ) from error
        return ""

    def _write(
        self,
        found: _Profiles,
        entries: dict[str, dict[str, Any] | None],
        *,
        renamed: tuple[str, str] | None = None,
        default: str | None = None,
        copied: str | None = None,
        keep_refused: bool = True,
    ) -> None:
        try:
            if not found.written:
                spec = found.specs[found.default]
                save_default_profile(found.default, spec, (), self._path)
            edit_model_profiles(
                entries,
                renamed=renamed,
                default=default,
                copied=copied,
                path=self._path,
            )
        except (ConfigError, OSError) as error:
            raise Refusal(str(error)) from error
        apply_profiles(self._manager, self._path, keep_refused=keep_refused)


def _copy_name(name: str, ending: str) -> str:
    return name[: _NAME_LIMIT - len(ending)].rstrip() + ending


def _names(files: list[Path]) -> str:
    return ", ".join(file.name for file in files)


def _shown(spec: ProfileSpec) -> dict[str, str]:
    """A profile's values as the page was sent them."""
    return {
        "model": spec.model,
        "effort": spec.effort or "",
        "limit": limit_text(spec.autocompact) if spec.autocompact else "",
    }


def build_profile_routes(
    manager: SessionManager,
    models: ModelSettings,
    path: Path = Path("config.yaml"),
    *,
    renames: Path,
    agents: AgentRegistry,
) -> list[Route]:
    """Build the routes that show and change the model profiles.

    Args:
        manager: Holds the live profiles and knows the chats.
        models: The model names there are, and the effort each runs on.
        path: The config file.
        renames: Where a rename is written down until its chats have it.
        agents: The agent files, which may name a profile.

    Returns:
        ``GET /profiles`` and the ``POST`` routes below it.
    """
    page = _Page(manager, models, path, renames, agents)

    async def show(request: Request) -> Response:
        return JSONResponse(await page.show())

    async def check(body: Body) -> Response:
        model = string(body, "model").strip()
        said = await page.check(string(body, "was"), model, string(body, "limit"))
        return JSONResponse(said)

    async def save(body: Body) -> Response:
        status, said = await page.save(body)
        return PlainTextResponse(said, status)

    async def make_default(body: Body) -> Response:
        await page.make_default(string(body, "name"))
        return PlainTextResponse("")

    async def duplicate(body: Body) -> Response:
        return PlainTextResponse(page.duplicate(string(body, "name")))

    async def delete(body: Body) -> Response:
        answer = await page.delete(string(body, "name"), string(body, "agreed"))
        return PlainTextResponse(answer)

    # Held from reading config.yaml to writing it: else two saves at once both
    # pass as unchanged, and the later one undoes the earlier.
    writing = asyncio.Lock()

    def alone(
        action: Callable[[Body], Awaitable[Response]],
    ) -> Callable[[Body], Awaitable[Response]]:
        async def run(body: Body) -> Response:
            async with writing:
                return await action(body)

        return run

    actions = {
        "check": check,
        "save": alone(save),
        "default": alone(make_default),
        "duplicate": alone(duplicate),
        "delete": alone(delete),
    }
    return [
        Route("/profiles", show, methods=["GET"]),
        *(
            Route(f"/profiles/{name}", answering(action), methods=["POST"])
            for name, action in actions.items()
        ),
    ]
