"""Subagent tool filters: a profile plus allow/deny globs, resolved to a predicate.

A tool is admitted when the profile admits it (``readonly``: its spec is
``read_only``; a configured profile: its ``allow`` globs, empty meaning all),
the ``allow`` globs admit it (empty meaning all), and neither the profile's
``deny`` nor ``deny`` matches it. The predicate reads a ``ToolSpec`` when the
filter runs, so tools registered late (MCP) are classified too; they carry no
``read_only`` flag, so ``readonly`` leaves them out.
"""

from collections.abc import Callable, Mapping, Sequence

from chief.config import ToolProfile
from chief.config.coerce_profiles import READONLY, list_problem
from chief.provider.base import ToolSpec
from chief.tools.registry import matches

ToolFilter = Callable[[ToolSpec], bool]


class ToolFilterError(ValueError):
    """An allow/deny conflict, an unknown profile, or a denied ``send_msg``."""


def resolve_tool_filter(
    profile: str | None,
    allow: Sequence[str],
    deny: Sequence[str],
    profiles: Mapping[str, ToolProfile],
) -> ToolFilter:
    """Build the predicate for one layer: a profile plus allow and deny lists.

    Args:
        profile: The profile's name; None or empty for none.
        allow: Allow globs; empty admits every tool.
        deny: Deny globs.
        profiles: The configured ``tool_profiles`` (already validated).

    Returns:
        Whether a tool spec is admitted.

    Raises:
        ToolFilterError: For an unknown profile, an allow/deny conflict, or a
            deny of ``send_msg``.
    """
    if problem := list_problem(allow, deny):
        raise ToolFilterError(problem)
    if profile and profile != READONLY and profile not in profiles:
        known = ", ".join([READONLY, *profiles])
        raise ToolFilterError(f"unknown tool_profile '{profile}' (known: {known})")
    readonly = profile == READONLY
    named = profiles.get(profile or "", ToolProfile())
    allow, denied = tuple(allow), (*deny, *named.deny)

    def admits(spec: ToolSpec) -> bool:
        if readonly:
            in_profile = spec.read_only
        else:
            in_profile = not named.allow or matches(spec.name, named.allow)
        return (
            in_profile
            and (not allow or matches(spec.name, allow))
            and not matches(spec.name, denied)
        )

    return admits
