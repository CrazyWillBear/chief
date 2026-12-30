"""Coercion for ``tool_profiles``, apart from coerce.py for its size.

``list_problem`` is also the check ``chief.subagents.tool_filter`` runs on an
agent file's or a spawn's lists, so the two refuse the same things.
"""

import fnmatch
from collections.abc import Sequence
from typing import Any

from chief.config.coerce import mapping
from chief.config.schema import FULL, TEXTING, ConfigError, ToolProfile

#: The built-in profile computed from the tool specs.
READONLY = "readonly"
#: A detached subagent's only line to its parent, so no list may deny it.
PARENT_TOOL = "send_msg"


def list_problem(allow: Sequence[str], deny: Sequence[str]) -> str | None:
    """Why a pair of allow and deny lists cannot be honoured, if it can't.

    Args:
        allow: The allow globs.
        deny: The deny globs.

    Returns:
        The reason (a pattern in both lists, or a deny glob matching
        ``send_msg``), or None when the lists are fine.
    """
    if shared := sorted(set(allow) & set(deny)):
        return f"{', '.join(shared)} in both allow and deny"
    if any(fnmatch.fnmatchcase(PARENT_TOOL, pattern) for pattern in deny):
        return f"{PARENT_TOOL} can't be denied: a subagent needs it to reach its parent"
    return None


def tool_profiles(raw: Any) -> dict[str, ToolProfile]:
    """Coerce ``tool_profiles``: per name, ``allow`` and ``deny`` glob lists.

    Args:
        raw: The raw ``tool_profiles`` mapping.

    Returns:
        The profiles by name.

    Raises:
        ConfigError: If a profile is not a mapping, has a key other than
            ``allow``/``deny``, a list that is not a list of names, a pattern
            in both lists, a deny of ``send_msg``, or is named ``readonly`` or
            ``full``.
    """
    out: dict[str, ToolProfile] = {}
    for name, spec in mapping(raw, "tool_profiles").items():
        key = f"tool_profiles.{name}"
        if name in (READONLY, FULL):
            raise ConfigError(f"{key}: {name} is built in and can't be redefined")
        spec = mapping(spec, key)
        if unknown := sorted(set(spec) - {"allow", "deny"}):
            raise ConfigError(f"{key}: unknown key {', '.join(map(str, unknown))}")
        allow, deny = _names(spec.get("allow"), key), _names(spec.get("deny"), key)
        if problem := list_problem(allow, deny):
            raise ConfigError(f"{key}: {problem}")
        if name == TEXTING and not allow:
            raise ConfigError(
                f"{key}: texting is the list chats with others use, "
                "so it needs an allow"
            )
        out[str(name)] = ToolProfile(allow=allow, deny=deny)
    return out


def _names(value: Any, key: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(v, str) and v for v in value):
        return tuple(value)
    raise ConfigError(f"{key}: allow and deny must be a list of tool names or globs")
