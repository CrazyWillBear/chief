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


# What a change loosens, "" for nothing, None where there is no rule for it.
_Rule = Callable[[Any, Any], str | None]
_CHECK = "check this one"
_REPLACES = "replaces the schedule there is now, also if it was changed since"


def _raised(why: str) -> _Rule:
    return lambda old, new: why if new > old else ""


def _cap(old: float, new: float) -> str:
    if not old:  # there was no cap
        return ""
    if not new:
        return "there is no spending cap"
    return "more can be spent" if new > old else ""


def _quiet(old: str, new: str) -> str:
    if _quiet_minutes(old) - _quiet_minutes(new):
        return "scheduled prompts can wake it at times that were quiet"
    return ""


def _threshold(old: float, new: float) -> str:
    # Text scoring at or above it is flagged, so a higher one lets more through.
    return f"{'less' if new > old else 'more'} is flagged as a prompt injection"


def _guard(old: StreamPolicy | None, new: StreamPolicy | None) -> str | None:
    if old and old.send_guard and not (new and new.send_guard):
        return "sends are no longer guarded"
    return None


# A setting without one is always to be checked, as is a change its rule passes over.
_RULES: dict[str, _Rule] = {
    "budget_cap_usd": _cap,
    "budget_warn_ratio": _raised("you are warned later"),
    "quiet_hours": _quiet,
    "shell_timeout_seconds": _raised("a command can run longer"),
    "shell_output_limit": _raised("more of a command's output reaches the model"),
    "typesafe_screen_threshold": _threshold,
    "stream_channel_defaults": _guard,
    "squads_max_members": _raised("more members join without asking you"),
    "squads_max_concurrent": _raised("more squad turns run at once"),
    "squads_max_subagents": _raised("squad members can run more subagents"),
    "squads_outside_wakes_per_hour": _raised(
        "outside members can wake their leader more often"
    ),
    "peers_loop_warn_count": _raised("a loop between chats is flagged later"),
}


def setting_lines(old: Config, new: Config) -> list[str]:
    """Say on the card what changes in each setting.

    Args:
        old: What chief runs on.
        new: What config.yaml says now.

    Returns:
        ``key: old -> new`` for each changed one, a mapping's entry by entry, with
        what it loosens or that it is to be checked.

    Raises:
        ValueError: If a changed update schedule is no schedule.
    """
    lines = []
    for name in SETTINGS:
        was, now = getattr(old, name), getattr(new, name)
        if was == now:
            continue
        key = yaml_key(name)
        if name == "update_schedule":
            lines.append(_schedule_line(key, was, new))
        elif isinstance(was, Mapping):
            lines += [
                _line(
                    f"{key}.{json.dumps(entry)}", name, was.get(entry), now.get(entry)
                )
                for entry in sorted({*was, *now})
                if was.get(entry) != now.get(entry)
            ]
        else:
            lines.append(_line(key, name, was, now))
    return lines


def _line(key: str, name: str, was: Any, now: Any) -> str:
    rule = _RULES.get(name)
    why = None if rule is None else rule(was, now)
    why = _CHECK if why is None else why
    line = f"{key}: {_shown(was)} -> {_shown(now)}"
    return f"{line}: {why}" if why else line


def _schedule_line(key: str, was: str, new: Config) -> str:
    now = new.update_schedule
    line = f"{key}: {_shown(was)} -> {_shown(now)}"
    if not now:
        return (
            f"{line}: removes the schedule there is now, also if it was changed since"
        )
    # A boot only logs a bad one, but here it would take the working one with it.
    try:
        validate_spec(now)
    except ValueError as exc:
        raise ValueError(f"update.schedule: {exc}") from None
    if new.update_autonomy == "off":
        return f"{line}: update.autonomy is off, so no update check is scheduled"
    why = (
        _CHECK
        if was
        else "updates then install by themselves, as update.autonomy allows"
    )
    return f"{line}: {why}; {_REPLACES}"


def _shown(value: object) -> str:
    if value is None:
        return "unset"
    if isinstance(value, StreamPolicy):
        value = value.to_dict()
    return json.dumps(value, default=str)
