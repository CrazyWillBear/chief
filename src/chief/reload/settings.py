"""The plain settings a reload sets live, and what its card says of each.

``chief.boot.reload_settings`` sets them.
"""

import json
from collections.abc import Callable, Mapping
from typing import Any

from chief.config import Config
from chief.config.load import yaml_key
from chief.cron.timing import parse_quiet_hours, validate_spec
from chief.policy import StreamPolicy

#: The Config fields among them.
SETTINGS = (
    "budget_cap_usd",
    "budget_warn_ratio",
    "quiet_hours",
    "compaction_ratio",
    "compaction_limit",
    "compaction_keep_chat",
    "compaction_keep_recent",
    "compaction_trim_tool_tokens",
    "compaction_note_max_tokens",
    "compaction_prompt_file",
    "compaction_message_budget",
    "compaction_windows",
    "compaction_default_window",
    "compaction_idle_global_s",
    "compaction_idle_default_s",
    "squads_max_members",
    "squads_max_concurrent",
    "squads_max_subagents",
    "squads_quiet_minutes",
    "squads_outside_wakes_per_hour",
    "peers_loop_warn_count",
    "peers_loop_window_s",
    "subagents_idle_timeout_s",
    "shell_timeout_seconds",
    "shell_output_limit",
    "stream_channel_defaults",
    "typesafe_screen_threshold",
    "update_schedule",
)


def _quiet_minutes(raw: str) -> set[int]:
    """The minutes of the day inside the quiet hours."""
    if (window := parse_quiet_hours(raw)) is None:
        return set()
    start, end = (t.hour * 60 + t.minute for t in window)
    return {m % 1440 for m in range(start, end if start <= end else end + 1440)}


def _raised(why: str) -> Callable[[Any, Any], str]:
    return lambda old, new: why if new > old else ""


# What to add to a line whose change loosens something, by field.
_LOOSENS: dict[str, Callable[[Any, Any], str]] = {
    "budget_cap_usd": lambda old, new: (
        ""
        if not old  # there was no cap
        else "there is no spending cap"
        if not new
        else "more can be spent"
        if new > old
        else ""
    ),
    "quiet_hours": lambda old, new: (
        "scheduled prompts can wake it at times that were quiet"
        if _quiet_minutes(old) - _quiet_minutes(new)
        else ""
    ),
    "shell_timeout_seconds": _raised("a command can run longer"),
    "shell_output_limit": _raised("more of a command's output reaches the model"),
    # Text scoring at or above it is flagged, so a higher one lets more through.
    "typesafe_screen_threshold": lambda old, new: (
        "less is flagged as a prompt injection"
        if new > old
        else "more is flagged as a prompt injection"
    ),
    "squads_max_members": _raised("more members join without asking you"),
    "squads_outside_wakes_per_hour": _raised(
        "outside members can wake their leader more often"
    ),
}


def setting_lines(old: Config, new: Config) -> list[str]:
    """Say on the card what changes in each setting.

    Args:
        old: What chief runs on.
        new: What config.yaml says now.

    Returns:
        ``key: old -> new`` for each changed one, a mapping's entry by entry.

    Raises:
        ValueError: If a changed update schedule is no schedule.
    """
    lines = []
    for name in SETTINGS:
        was, now = getattr(old, name), getattr(new, name)
        if was == now:
            continue
        key = yaml_key(name)
        if isinstance(was, Mapping):
            lines += [
                f"{key}.{entry}: {_shown(was.get(entry))} -> {_shown(now.get(entry))}"
                for entry in sorted({*was, *now})
                if was.get(entry) != now.get(entry)
            ]
            continue
        line = f"{key}: {_shown(was)} -> {_shown(now)}"
        if why := _LOOSENS.get(name, lambda *_: "")(was, now):
            line += f": {why}"
        if name == "update_schedule" and now:
            line += _check_schedule(new)
        lines.append(line)
    return lines


def _check_schedule(new: Config) -> str:
    # A boot only logs a bad one, but here it would take the working one with it.
    try:
        validate_spec(new.update_schedule)
    except ValueError as exc:
        raise ValueError(f"update.schedule: {exc}") from None
    off = new.update_autonomy == "off"
    return ": update.autonomy is off, so no update check is scheduled" if off else ""


def _shown(value: object) -> str:
    if value is None:
        return "unset"
    if isinstance(value, StreamPolicy):
        value = value.to_dict()
    return json.dumps(value, default=str)
