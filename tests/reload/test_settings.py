"""What a reload's card says about the settings it sets live."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chief.config import Config
from chief.policy import RICH, StreamPolicy
from chief.reload.settings import setting_lines


def lines(old: dict[str, Any], new: dict[str, Any]) -> str:
    return "\n".join(setting_lines(Config(**old), Config(**new)))


def test_each_changed_key_is_one_line_and_unchanged_ones_none() -> None:
    assert not setting_lines(Config(), Config())
    said = lines(
        {"compaction_keep_chat": 4, "compaction_prompt_file": Path("a.md")},
        {"compaction_keep_chat": 5, "compaction_prompt_file": Path("b.md")},
    )
    assert said == (
        'compaction.keep_chat: 4 -> 5\ncompaction.prompt_file: "a.md" -> "b.md"'
    )


def test_a_mapping_is_said_entry_by_entry() -> None:
    said = lines(
        {"compaction_windows": {"a": 1, "b": 2}},
        {"compaction_windows": {"b": 2, "c": 3}},
    )
    assert said == (
        "compaction.windows.a: 1 -> unset\ncompaction.windows.c: unset -> 3"
    )
    said = lines(
        {"stream_channel_defaults": {"web": RICH}},
        {"stream_channel_defaults": {"web": StreamPolicy()}},
    )
    assert said.startswith('stream.channel_defaults.web: {"deltas": true')


@pytest.mark.parametrize(
    ("key", "old", "new", "why"),
    [
        ("budget_cap_usd", 5.0, 9.0, "more can be spent"),
        ("budget_cap_usd", 5.0, 0.0, "there is no spending cap"),
        ("shell_timeout_seconds", 20.0, 60.0, "a command can run longer"),
        ("shell_output_limit", 100, 200, "more of a command's output"),
        ("quiet_hours", "22:00-07:00", "", "at times that were quiet"),
        ("quiet_hours", "22:00-07:00", "23:00-07:00", "at times that were quiet"),
        ("quiet_hours", "22:00-07:00", "23:00-08:00", "at times that were quiet"),
        ("typesafe_screen_threshold", 0.5, 0.9, "less is flagged"),
        ("typesafe_screen_threshold", 0.9, 0.5, "more is flagged"),
        ("squads_max_members", 2, 3, "without asking you"),
        ("squads_outside_wakes_per_hour", 2, 3, "wake their leader more"),
    ],
)
def test_a_line_that_loosens_says_so(key: str, old: Any, new: Any, why: str) -> None:
    assert why in lines({key: old}, {key: new})


@pytest.mark.parametrize(
    ("key", "old", "new"),
    [
        ("budget_cap_usd", 9.0, 5.0),
        ("budget_cap_usd", 0.0, 5.0),
        ("shell_timeout_seconds", 60.0, 20.0),
        ("quiet_hours", "23:00-07:00", "22:00-08:00"),
        ("quiet_hours", "", "22:00-07:00"),
        ("squads_max_members", 3, 2),
    ],
)
def test_a_line_that_tightens_says_no_more(key: str, old: Any, new: Any) -> None:
    said = lines({key: old}, {key: new})
    assert said.count(": ") == 1 and " -> " in said


def test_a_bad_update_schedule_changes_nothing() -> None:
    with pytest.raises(ValueError, match="update.schedule"):
        setting_lines(Config(), Config(update_schedule="every day"))
    bad = Config(update_schedule="every day")
    assert not setting_lines(bad, bad)  # as it was at boot, still


def test_a_schedule_with_autonomy_off_says_there_is_none() -> None:
    new = replace(Config(), update_schedule="0 4 * * *", update_autonomy="off")
    said = "\n".join(setting_lines(Config(), new))
    assert "no update check is scheduled" in said
