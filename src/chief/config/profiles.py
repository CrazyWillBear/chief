"""Reads ``model_profiles``: a name for a model, an effort and a compaction limit.

A broken entry is left out and told rather than refused, so that a hand edit
never stops the daemon from starting.
"""

import re
from collections.abc import Mapping, Set
from typing import Any

from chief.config import coerce
from chief.config.schema import ConfigError, ProfileSpec

# A model id is ``vendor/model``; ``/model`` takes those, ``default`` and ``jev``.
_MODEL_ID = re.compile(r"[^\s/]+/[^\s]*[^\s/]")
_RESERVED = frozenset({"default", "jev"})
_KEYS = frozenset({"model", "effort", "autocompact"})
# The keys that a profile replaces, each with the value that counts as not set.
_REPLACED = (
    ("models", "default", None),
    ("models", "default_effort", None),
    ("compaction", "limit", 0),
    ("compaction", "ratio", 0.40),
)


def name_problem(name: str, models: Set[str]) -> str | None:
    """Say why a profile can't have this name, or None when it can.

    Args:
        name: The name wanted.
        models: Every model name a chat could be set to.
    """
    if name in models or name in _RESERVED or _MODEL_ID.fullmatch(name):
        return "a profile can't have a model's name, since /model takes both"
    return None


def _spec(name: str, raw: Any) -> ProfileSpec:
    """Read one entry, or raise :class:`ConfigError` saying what is wrong."""
    entry = coerce.mapping(raw, f"model_profiles.{name}")
    if unknown := sorted(map(str, set(entry) - _KEYS)):
        raise ConfigError(f"unknown key {', '.join(unknown)}")
    model = entry.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError("it needs a model")
    effort = coerce.effort(entry.get("effort"), "effort")
    if not (effort is None or isinstance(effort, str)):
        raise ConfigError("effort is one word, such as high, or off")
    limit = entry.get("autocompact") or 0
    tokens = type(limit) is int and limit >= 0
    if not (tokens or (isinstance(limit, float) and 0 < limit <= 1)):
        raise ConfigError("autocompact is a number of tokens, or a share like 0.4")
    return ProfileSpec(model.strip(), effort, limit)


def read_profiles(
    raw: Mapping[str, Any], aliases: Set[str]
) -> tuple[dict[str, ProfileSpec], str, list[str]]:
    """Read the profiles and the default one's name from a raw config.

    Args:
        raw: The config as parsed.
        aliases: The model aliases, whose names no profile may take.

    Returns:
        The usable profiles, the default one's name ("" when there are none),
        and what the owner should be told.
    """
    block = raw.get("model_profiles")
    if block is None:
        return {}, "", []
    if not isinstance(block, Mapping):
        return {}, "", ["model_profiles must map names to profiles, so it is ignored"]
    specs: dict[str, ProfileSpec] = {}
    notices: list[str] = []
    for key, entry in block.items():
        name = str(key)
        try:
            specs[name] = _spec(name, entry)
        except ConfigError as exc:
            notices.append(f"model_profiles.{name} is left out: {exc}")
    # A profile may not share its name with any model a chat could be set to.
    old_default = coerce.mapping(raw.get("models"), "models").get("default")
    models = {*aliases, str(old_default), *(s.model for s in specs.values())}
    for name, why in [(n, name_problem(n, models)) for n in specs]:
        if why:
            del specs[name]
            notices.append(f"model_profiles.{name} is left out: {why}")
    if not specs:
        return {}, "", notices
    named = raw.get("default_profile")
    # A hand edit may leave a number here, or a list, which is no name at all.
    default = "" if isinstance(named, list | Mapping) else str(named)
    if named is None or default not in specs:
        first = next(iter(specs))
        notices.append(
            f"default_profile names no profile that works ({named!r}), so "
            f"{first} is the default"
        )
        default = first
    if unused := [
        f"{block}.{key}"
        for block, key, unset in _REPLACED
        if coerce.mapping(raw.get(block), block).get(key) not in (None, "", unset)
    ]:
        notices.append(
            f"config.yaml sets {', '.join(unused)}, which no longer counts: model "
            "profiles decide. Change the default profile with /model-global, "
            "/effort-global or /autocompact default, or under model_profiles"
        )
    return specs, default, notices
