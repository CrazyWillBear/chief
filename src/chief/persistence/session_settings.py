"""What a chat's ``Settings.yaml`` may hold: its keys, and the shape of each.

Reading and writing the file is :mod:`chief.persistence.session_files`'s.
"""

from typing import Final, Literal, TypeGuard

from chief.permissions import read_permissions

# invalid says what each may hold; SessionFiles reports any other key.
KNOWN_KEYS = frozenset(
    {
        "model",
        "profile",
        "effort",
        "mcp",
        "pinned",
        "allow",
        "ask",
        "auto",
        "tools",
        "permissions",
        "autocompact",
        "name",
    }
)
MCP_LISTS = ("shown", "hidden")
_MCP_REASON = "'mcp' must map shown/hidden to lists of glob strings"
_AUTOCOMPACT_REASON = (
    "'autocompact' must be a number of tokens above 0, or a share like 0.4"
)
_TOOLS_REASON = (
    "'tools' must map set to a name or names, on and unasked to tool names, off to "
    "{tool: who}"
)
# The gate's per-chat rule lists; each holds rule strings, as the config's lists do.
RuleList = Literal["allow", "ask"]
RULE_LISTS = frozenset({"allow", "ask"})
# Keys written only through their own method (add_rule, set_auto, set_tool,
# set_tools_off, set_permission), which check what they write; set() refuses them.
OWN_WRITER_KEYS = frozenset({*RULE_LISTS, "auto", "tools", "permissions"})


def invalid(key: str, value: object) -> str | None:
    """Say why a known key's value is unusable, or None when it is fine.

    Args:
        key: One of ``KNOWN_KEYS``.
        value: Its value, as the file gave it.
    """
    if key == "tools":
        return None if valid_tools(value) else _TOOLS_REASON
    if key == "permissions":
        return read_permissions(value)[1]
    if key == "mcp":
        return None if valid_mcp(value) else _MCP_REASON
    if key == "autocompact":
        tokens = type(value) is int and value > 0
        share = isinstance(value, float) and 0 < value <= 1
        return None if tokens or share else _AUTOCOMPACT_REASON
    if key in ("pinned", "auto"):
        return None if isinstance(value, bool) else f"{key!r} must be true or false"
    if key in RULE_LISTS:
        return None if valid_rules(value) else f"{key!r} must be a list of rule strings"
    if isinstance(value, str) and value:
        return None
    return f"{key!r} must be a non-empty string"


_BOOL_KEY_NAMES: Final = {True: "on", False: "off"}


def tools_names(value: object) -> object:
    """Read hand-typed ``on:``/``off:`` keys as names; YAML 1.1 makes them booleans.

    Args:
        value: The ``tools`` value as YAML gave it.
    """
    if not isinstance(value, dict):
        return value
    return {
        (_BOOL_KEY_NAMES[key] if isinstance(key, bool) else key): item
        for key, item in value.items()
    }


def rule_texts(value: object) -> object:
    """Read a hand-typed ``- shell: git push`` item, a one-key mapping, as its rule.

    Args:
        value: The rule list as YAML gave it.
    """
    if not isinstance(value, list):
        return value
    return [
        f"{key}: {text}"
        if isinstance(item, dict)
        and len(item) == 1
        and isinstance(key := next(iter(item)), str)
        and isinstance(text := item[key], str)
        else item
        for item in value
    ]


def valid_rules(value: object) -> TypeGuard[list[str]]:
    """Whether ``value`` is a list of non-empty rule strings.

    Args:
        value: The value to check.
    """
    return isinstance(value, list) and all(
        isinstance(rule, str) and rule for rule in value
    )


def valid_tools(value: object) -> TypeGuard[dict[str, object]]:
    """Whether ``value`` maps only set, on, unasked and off, each to its shape.

    Args:
        value: The value to check.
    """
    if not isinstance(value, dict) or not set(value) <= {"set", "on", "unasked", "off"}:
        return False
    if "set" in value and not _list_names(value["set"]):
        return False
    for key in ("on", "unasked"):
        names = value.get(key, [])
        if not isinstance(names, list) or not all(_text(name) for name in names):
            return False
    off = value.get("off", {})
    return isinstance(off, dict) and all(_text(k) and _text(v) for k, v in off.items())


def _text(value: object) -> bool:
    """Whether ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def _list_names(value: object) -> bool:
    """Whether ``value`` is one list name, or a list of them; [] is none at all."""
    if isinstance(value, list):
        return all(_text(name) for name in value)
    return _text(value)


def valid_mcp(value: object) -> bool:
    """Whether ``value`` maps only shown/hidden to lists of non-empty strings.

    Args:
        value: The value to check.
    """
    return isinstance(value, dict) and all(
        key in MCP_LISTS
        and isinstance(globs, list)
        and all(isinstance(glob, str) and glob for glob in globs)
        for key, globs in value.items()
    )
