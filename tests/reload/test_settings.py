"""What a reload's card says about the settings it sets live."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chief.config import Config
from chief.policy import RICH, StreamPolicy
from chief.reload.settings import SETTINGS, setting_lines


def lines(old: dict[str, Any], new: dict[str, Any]) -> str:
    return "\n".join(setting_lines(Config(**old), Config(**new)))


def test_each_changed_key_is_one_line_and_unchanged_ones_none() -> None:
    assert not setting_lines(Config(), Config())
    said = lines(
        {"compaction_keep_chat": 4, "compaction_prompt_file": Path("a.md")},
        {"compaction_keep_chat": 5, "compaction_prompt_file": Path("b.md")},
    )
    assert said == (
        "compaction.keep_chat: 4 -> 5: check this one\n"
        'compaction.prompt_file: "a.md" -> "b.md": check this one'
    )


def test_a_mapping_is_said_entry_by_entry() -> None:
    said = lines(
        {"compaction_windows": {"a": 1, "b": 2}},
        {"compaction_windows": {"b": 2, "c": 3}},
    )
    assert said == (
        'compaction.windows."a": 1 -> unset: check this one\n'
        'compaction.windows."c": unset -> 3: check this one'
    )
    said = lines(
        {"stream_channel_defaults": {"web": RICH}},
        {"stream_channel_defaults": {"web": StreamPolicy()}},
    )
    assert said.startswith('stream.channel_defaults."web": {"deltas": true')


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


GUARDED = StreamPolicy(tools=True, send_guard=True)
NIGHT, LATER = "0 4 * * *", "0 5 * * *"
CHECK = "check this one"
# Every setting: a low and a high value, and the note going up and going down.
WALK: dict[str, tuple[Any, Any, str, str]] = {
    "budget_cap_usd": (5.0, 9.0, "more can be spent", ""),
    "budget_warn_ratio": (0.5, 0.9, "warned later", ""),
    "quiet_hours": ("23:00-07:00", "22:00-08:00", "", "at times that were quiet"),
    "compaction_ratio": (0.3, 0.5, CHECK, CHECK),
    "compaction_limit": (100, 200, CHECK, CHECK),
    "compaction_keep_chat": (4, 5, CHECK, CHECK),
    "compaction_keep_recent": (4, 5, CHECK, CHECK),
    "compaction_trim_tool_tokens": (100, 200, CHECK, CHECK),
    "compaction_note_max_tokens": (100, 200, CHECK, CHECK),
    "compaction_prompt_file": (Path("a"), Path("b"), CHECK, CHECK),
    "compaction_message_budget": (100, 200, CHECK, CHECK),
    "compaction_windows": ({"a": 1}, {"a": 2}, CHECK, CHECK),
    "compaction_default_window": (100, 200, CHECK, CHECK),
    "compaction_idle_global_s": (100, 200, CHECK, CHECK),
    "compaction_idle_default_s": (100, 200, CHECK, CHECK),
    "squads_max_members": (2, 3, "without asking you", ""),
    "squads_max_concurrent": (2, 3, "more squad turns", ""),
    "squads_max_subagents": (2, 3, "more subagents", ""),
    "squads_quiet_minutes": (10, 20, CHECK, CHECK),
    "squads_outside_wakes_per_hour": (2, 3, "wake their leader more", ""),
    "peers_loop_warn_count": (2, 3, "flagged later", ""),
    "peers_loop_window_s": (60.0, 90.0, CHECK, CHECK),
    "subagents_idle_timeout_s": (60, 90, CHECK, CHECK),
    "shell_timeout_seconds": (20.0, 60.0, "a command can run longer", ""),
    "shell_output_limit": (100, 200, "more of a command's output", ""),
    "stream_channel_defaults": (
        {"imessage": GUARDED},
        {"imessage": StreamPolicy(tools=True)},
        "no longer guarded",
        CHECK,
    ),
    "typesafe_screen_threshold": (0.5, 0.9, "less is flagged", "more is flagged"),
    "update_schedule": ("", NIGHT, "install by themselves", "removes the schedule"),
}


def test_every_setting_is_walked() -> None:
    assert set(WALK) == set(SETTINGS)


@pytest.mark.parametrize("name", SETTINGS)
def test_each_change_says_what_it_loosens_or_to_check_it(name: str) -> None:
    low, high, up, down = WALK[name]
    for old, new, note in ((low, high, up), (high, low, down)):
        said = lines({name: old}, {name: new})
        notes = [CHECK, *(n for row in WALK.values() for n in row[2:] if n)]
        if note:
            assert note in said
        else:
            assert not any(other in said for other in notes)


def test_a_changed_schedule_says_it_replaces_the_one_there_is() -> None:
    said = lines({"update_schedule": NIGHT}, {"update_schedule": LATER})
    assert CHECK in said
    assert "replaces the schedule there is now, also if it was changed" in said


def test_a_send_guard_lost_with_its_channel_is_said() -> None:
    said = lines(
        {"stream_channel_defaults": {"imessage": GUARDED}},
        {"stream_channel_defaults": {}},
    )
    assert "no longer guarded" in said


def test_a_name_in_a_mapping_cannot_start_a_line() -> None:
    said = setting_lines(Config(), Config(compaction_windows={"a\nfake: yes": 1}))
    assert len(said) == 1 and "\n" not in said[0]
