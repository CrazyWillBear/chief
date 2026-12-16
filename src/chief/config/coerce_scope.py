"""Coercion for ``gate.always_scope``, apart from coerce.py for its size."""

from typing import Any

from chief.config.coerce import mapping
from chief.config.schema import AlwaysScope, ConfigError


def always_scope(raw: Any) -> dict[str, AlwaysScope]:
    """Coerce ``gate.always_scope``: per tool, argument names or a scope hook.

    Args:
        raw: The raw ``gate.always_scope`` mapping.

    Returns:
        The scopes by tool name.

    Raises:
        ConfigError: If a tool's entry is neither a non-empty list of argument
            names nor ``{hook: <package>}``.
    """
    # Refused rather than dropped: a scope that failed to load would leave the
    # tool's "always" covering every call.
    out: dict[str, AlwaysScope] = {}
    for name, spec in mapping(raw, "gate.always_scope").items():
        if isinstance(spec, list) and spec and all(_named(arg) for arg in spec):
            out[str(name)] = AlwaysScope(args=tuple(spec))
        elif isinstance(spec, dict) and set(spec) == {"hook"} and _named(spec["hook"]):
            out[str(name)] = AlwaysScope(hook=spec["hook"])
        else:
            raise ConfigError(
                f"gate.always_scope.{name} must be a list of argument names or "
                f"{{hook: <package>}} — got {spec!r}"
            )
    return out


def _named(value: Any) -> bool:
    return isinstance(value, str) and bool(value)
