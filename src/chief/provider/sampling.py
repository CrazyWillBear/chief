"""The sampling policy: which effort and temperature each model call sends.

It wraps the routed provider (:func:`chief.provider.factory.build_provider`),
so every caller goes through it. Effort, first match wins: an alias's
``effort: off`` never sends one; then the level the caller asked for (a
thread's ``/effort`` or the default effort, see :mod:`chief.agent.model_defaults`,
where ``off`` sends none); then the alias's own level; then ``medium``. Background
calls (compaction, classifiers, the screen) ask for none. The temperature is sent
unless the alias has ``temperature: off`` or its backend is the anthropic kind,
which never sends one.

A setting a provider rejects is retried within the same call, before anything
was yielded: a refused level falls back to ``medium``; a refused ``medium``
drops effort and turns it off for that model, here and in config.yaml, as a
refused temperature does. A refusal is a 400 whose error message names the
setting; an echoed model id (``phi-4-reasoning``) and OpenRouter's
``metadata.raw`` are not read. What changed rides out on the final
:class:`~chief.provider.base.Completion`.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Mapping, Set
from dataclasses import dataclass, replace
from typing import Any

from chief.config import OFF, AliasSpec
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    Provider,
    ProviderError,
    ProviderEvent,
    Sampling,
    ToolSpec,
)

logger = logging.getLogger(__name__)

MEDIUM = "medium"
#: The thread effort word that clears its level back to the model's own.
DEFAULT = "default"
_EFFORT = "effort"
_TEMPERATURE = "temperature"
#: Appended to a refused request the policy could not act on.
HINT = (
    "if this model rejects effort or temperature, set effort: off / "
    "temperature: off on its alias in config.yaml"
)
# Both backends raise "<Name> HTTP <status>: <body>" for a refused request.
_BAD_REQUEST = re.compile(r"\bHTTP 400: (.*)", re.DOTALL)
_NAMES_TEMPERATURE = re.compile(r"\btemperature\b", re.IGNORECASE)
_NAMES_EFFORT = re.compile(
    r"\b(?:reasoning_effort|output_config|effort|reasoning)\b", re.IGNORECASE
)

#: Saves ``<setting>: off`` for a model in config.yaml, given the model, the
#: setting and its alias before the change; True once the file says so.
TurnOff = Callable[[str, str, AliasSpec], bool]


@dataclass(frozen=True)
class _Learned:
    """One setting a provider refused, and how the model was reached then."""

    route: tuple[str | None, str]  # the endpoint and the model id
    value: str | bool
    refused: str | None = None  # the alias's own level that medium stands in for
    saved: bool = False


class SamplingPolicy:
    """A provider that picks each call's effort and temperature (module doc)."""

    def __init__(
        self,
        inner: Provider,
        aliases: dict[str, AliasSpec],
        turn_off: TurnOff,
        no_temperature: Set[str] = frozenset(),
        endpoints: Mapping[str, str] | None = None,
    ) -> None:
        """Wrap a provider.

        Args:
            inner: The provider each call goes to.
            aliases: Each model's alias settings. A learned refusal is written
                into it, so whoever shares it (``/effort``) sees it too.
            turn_off: Saves a learned refusal to config.yaml.
            no_temperature: Backends that never send a temperature (the
                anthropic kind), so none of their 400s refuses one.
            endpoints: Each backend's address, by name.
        """
        self._inner = inner
        self._aliases = aliases
        self._turn_off = turn_off
        self._no_temperature = no_temperature
        self._endpoints = dict(endpoints or {})
        # By (model, setting): what was refused since it was last read from the file.
        self._learned: dict[tuple[str, str], _Learned] = {}

    def swap(
        self,
        inner: Provider,
        aliases: Mapping[str, AliasSpec],
        no_temperature: Set[str],
        endpoints: Mapping[str, str],
    ) -> None:
        """Send later calls elsewhere; a running one finishes where it started.

        Args:
            inner: As in the constructor, like the rest.
            aliases: The settings config.yaml now gives, which replace those in
                the shared table. What was learned and could not be saved stays,
                for a model still reached the same way.
            no_temperature: As in the constructor.
            endpoints: As in the constructor.
        """
        self._inner = inner
        self._no_temperature = no_temperature
        self._endpoints = dict(endpoints)
        table = self.learned(aliases, saved=False)
        self._learned = {
            key: entry
            for key, entry in self._learned.items()
            if not entry.saved and self._holds(key[0], entry, aliases)
        }
        self._aliases.clear()
        self._aliases.update(table)

    def learned(
        self, table: Mapping[str, AliasSpec], *, saved: bool
    ) -> dict[str, AliasSpec]:
        """``table`` with what refusals taught laid over it.

        Args:
            table: Alias settings as config.yaml gives them.
            saved: Also what was written to config.yaml since it was last read.

        Returns:
            A new table.
        """
        out = dict(table)
        for (model, setting), entry in self._learned.items():
            if (entry.saved and not saved) or not self._holds(model, entry, table):
                continue
            alias = out.get(model) or AliasSpec(backend="default", model=model)
            if setting == _EFFORT:
                out[model] = replace(alias, effort=str(entry.value))
            else:
                out[model] = replace(alias, temperature=bool(entry.value))
        return out

    def _holds(
        self, model: str, entry: _Learned, table: Mapping[str, AliasSpec]
    ) -> bool:
        """Whether what was learned still says something about ``model``."""
        alias = table.get(model) or AliasSpec(backend="default", model=model)
        return entry.route == self._route(alias) and (
            entry.refused is None or alias.effort == entry.refused
        )

    def _route(self, alias: AliasSpec) -> tuple[str | None, str]:
        return self._endpoints.get(alias.backend), alias.model

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        """Stream one call, retrying a refused setting before any output.

        Args:
            model: Model name the caller uses.
            messages: Transcript in the OpenAI dict shape.
            tools: Tools the model may call.
            sampling: ``effort`` is the level the caller asks for (None: the
                model's default); ``temperature`` False never sends it.
        """
        inner, alias = self._inner, self._alias(model)
        requested = sampling.effort or alias.effort or MEDIUM
        chosen = None if OFF in (alias.effort, requested.lower()) else requested
        temperature = alias.temperature and alias.backend not in self._no_temperature
        sent = Sampling(chosen, sampling.temperature and temperature)
        notes: list[str] = []
        while True:
            yielded = False
            try:
                async for event in inner.stream(
                    model=model, messages=messages, tools=tools, sampling=sent
                ):
                    if isinstance(event, Completion):
                        current = inner is self._inner
                        event = self._settle(event, model, chosen, sent, notes, current)
                    yielded = True
                    yield event
                return
            except ProviderError as error:
                if yielded:
                    raise
                # A swap mid-call: the refusal says nothing of the new backend.
                current = inner is self._inner
                sent = self._fallback(model, alias, error, sent, notes, current)

    def _fallback(
        self,
        model: str,
        alias: AliasSpec,
        error: ProviderError,
        sent: Sampling,
        notes: list[str],
        current: bool,
    ) -> Sampling:
        """Return what to send after ``error``; re-raise it when no retry helps."""
        refused = _refused(error, sent, alias.model)
        if refused == _TEMPERATURE:
            notes.append(self._learn(model, _TEMPERATURE, error, current))
            return replace(sent, temperature=False)
        if refused == _EFFORT and sent.effort != MEDIUM:
            logger.info("%s refused effort %s; retrying at medium", model, sent.effort)
            return replace(sent, effort=MEDIUM)
        if refused == _EFFORT:
            notes.append(self._learn(model, _EFFORT, error, current))
            return replace(sent, effort=None)
        if _BAD_REQUEST.search(str(error)):
            raise ProviderError(f"{error} — {HINT}") from error
        raise error

    def _learn(
        self, model: str, setting: str, error: ProviderError, current: bool
    ) -> str:
        """Turn ``setting`` off for ``model``, here and in config; return the note."""
        if not current:
            return f"{model} doesn't take {setting}; sent without it"
        key = (model, setting)
        entry = self._learned.get(key)
        if entry is None or entry.value == MEDIUM:  # else a call beside this one did
            alias = self._alias(model)
            off: str | bool = OFF if setting == _EFFORT else False
            if setting == _EFFORT:
                self._aliases[model] = replace(alias, effort=OFF)
            else:
                self._aliases[model] = replace(alias, temperature=False)
            logger.warning("%s refused %s; turning it off: %s", model, setting, error)
            saved = self._turn_off(model, setting, alias)
            entry = _Learned(self._route(alias), off, saved=saved)
            self._learned[key] = entry
        if entry.saved:
            return f"{model} doesn't take {setting}; turned it off in config.yaml"
        return (
            f"{model} doesn't take {setting}; turned it off until restart "
            "(config.yaml could not be saved, see the log)"
        )

    def _settle(
        self,
        completion: Completion,
        model: str,
        chosen: str | None,
        sent: Sampling,
        notes: list[str],
        current: bool,
    ) -> Completion:
        """Put what this call changed on its final event."""
        rejected = None
        if chosen not in (None, MEDIUM) and sent.effort == MEDIUM:
            rejected = chosen
            notes.append(f"{model} rejected {chosen}; using medium")
            alias = self._alias(model)
            if current and alias.effort == chosen:
                # The alias's own level: later calls go to medium straight away.
                self._aliases[model] = replace(alias, effort=MEDIUM)
                self._learned[(model, _EFFORT)] = _Learned(
                    self._route(alias), MEDIUM, refused=chosen
                )
        if not notes:
            return completion
        return replace(completion, notes=tuple(notes), rejected_effort=rejected)

    def _alias(self, model: str) -> AliasSpec:
        """``model``'s alias; an unaliased model is the default backend's own."""
        return self._aliases.get(model) or AliasSpec(backend="default", model=model)


def _refused(error: ProviderError, sent: Sampling, model_id: str) -> str | None:
    """Name the setting this call sent that a 400's error message names, if any.

    ``model_id`` is the id the provider saw (never the alias name, which it did
    not); a message echoing it (``phi-4-reasoning`` is not a valid model ID)
    does not name a setting.
    """
    match = _BAD_REQUEST.search(str(error))
    if match is None:
        return None
    ids = {model_id, model_id.rsplit("/", 1)[-1]}
    echoed = "|".join(map(re.escape, sorted(ids, key=len, reverse=True)))
    message = re.sub(rf"\b(?:{echoed})\b", " ", _message(match.group(1)), flags=re.I)
    # Temperature first: "temperature is not supported with reasoning" refuses
    # the temperature, and dropping it costs the least.
    if sent.temperature and _NAMES_TEMPERATURE.search(message):
        return _TEMPERATURE
    if sent.effort is not None and _NAMES_EFFORT.search(message):
        return _EFFORT
    return None


def _message(body: str) -> str:
    """The message an error body carries; all of it when it is not JSON.

    ``error.message``, a top-level ``message`` or a string ``error``: never
    OpenRouter's ``metadata.raw`` or the rest of the body.
    """
    try:
        parsed = json.loads(body)
    except ValueError:
        return body
    error = parsed.get("error", parsed) if isinstance(parsed, dict) else parsed
    if isinstance(error, dict):
        error = error.get("message")
    return error if isinstance(error, str) else ""
