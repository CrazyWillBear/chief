"""What a reload's card says about the settings it sets live."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from chief.config import AliasSpec, BackendSpec, ClassifierSettings, Config, ProfileSpec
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
SENT = "chats are sent there"
SENT_KEY = "chats and the key are sent there"
SCREENED = "screened text and the key are sent there"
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
    "models": ({"default": "a/b"}, {"default": "c/d"}, CHECK, CHECK),
    "temperature": (0.1, 0.2, CHECK, CHECK),
    "default_effort": ("low", "high", CHECK, CHECK),
    "model_profiles": (
        {"a": ProfileSpec("a/b")},
        {"a": ProfileSpec("c/d")},
        CHECK,
        CHECK,
    ),
    "default_profile": ("a", "b", CHECK, CHECK),
    "profile_notices": (("one",), ("two",), "", ""),
    "classifiers": (
        {"wake": ClassifierSettings("a/b")},
        {"wake": ClassifierSettings("c/d")},
        CHECK,
        CHECK,
    ),
    "provider_aliases": (
        {"x": AliasSpec("default", "m1")},
        {"x": AliasSpec("default", "m2")},
        SENT,
        SENT,
    ),
    "provider_backends": (
        {"b": BackendSpec("https://one", "k")},
        {"b": BackendSpec("https://two", "k")},
        SENT,
        SENT,
    ),
    "provider_base_url": ("https://one", "https://two", SENT_KEY, SENT_KEY),
    "openrouter_api_key": ("key-one", "key-two", CHECK, CHECK),
    "typesafe_api_key": ("key-one", "key-two", CHECK, CHECK),
    "typesafe_base_url": ("https://one", "https://two", SCREENED, SCREENED),
    "typesafe_model": ("jev-1", "jev-2", CHECK, CHECK),
    "typesafe_usd_per_mtok": (0.1, 0.2, CHECK, "less is counted against"),
    "typesafe_timeout_s": (5.0, 9.0, CHECK, CHECK),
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


TRIPS = """---
name: guard
description: d
checks:
  - {name: wipes, question: "Wipes?", threshold: 0.5, reason: It wipes.}
---
Judge.
"""


def test_a_classifier_says_each_setting_and_what_gets_through(tmp_path: Path) -> None:
    (tmp_path / "guard.md").write_text(TRIPS)

    def said(old: ClassifierSettings, new: ClassifierSettings, name: str) -> str:
        return lines(
            {"classifiers": {name: old}, "classifiers_dir": tmp_path},
            {"classifiers": {name: new}, "classifiers_dir": tmp_path},
        )

    unset = ClassifierSettings()
    raised = ClassifierSettings("a/b", thresholds={"wipes": 0.9})
    assert said(unset, raised, "guard") == (
        'classifiers."guard".model: unset -> "a/b": check this one\n'
        'classifiers."guard".thresholds."wipes": unset -> 0.9: '
        "more gets through this check"
    )
    # Against the file's own 0.5, which an override that goes puts back.
    assert "0.9 -> unset: less gets through" in said(raised, unset, "guard")
    lower = ClassifierSettings(thresholds={"wipes": 0.2})
    assert "unset -> 0.2: less gets through" in said(unset, lower, "guard")
    # A check no file declares can't be compared.
    other = ClassifierSettings(thresholds={"gone": 0.9})
    assert said(unset, other, "guard").endswith("unset -> 0.9: check this one")
    # The screen's own threshold is compared with typesafe.screen_threshold.
    screen = ClassifierSettings(threshold=0.9)
    name = "injection-screen"
    assert said(unset, screen, name) == (
        'classifiers."injection-screen".threshold: unset -> 0.9: '
        "less is flagged as a prompt injection"
    )
    assert "0.9 -> unset: more is flagged" in said(screen, unset, name)


def test_a_shipped_classifiers_own_file_is_the_one_compared(tmp_path: Path) -> None:
    # As chief runs it: another file claiming the name does not answer for it.
    (tmp_path / "injection-screen.md").write_text(
        TRIPS.replace("guard", "injection-screen")
    )
    other = TRIPS.replace("guard", "injection-screen").replace("0.5", "0.95")
    (tmp_path / "aaa.md").write_text(other)
    said = lines(
        {"classifiers_dir": tmp_path},
        {
            "classifiers": {
                "injection-screen": ClassifierSettings(thresholds={"wipes": 0.7})
            },
            "classifiers_dir": tmp_path,
        },
    )
    assert "unset -> 0.7: more gets through" in said


def test_a_screen_threshold_the_classifier_overrides_says_it_is_unused() -> None:
    held = {"injection-screen": ClassifierSettings(threshold=0.7)}
    said = lines(
        {"classifiers": held},
        {"classifiers": held, "typesafe_screen_threshold": 0.9},
    )
    assert said.endswith('unused while classifiers."injection-screen".threshold is set')


def test_a_removed_alias_a_classifier_names_is_said() -> None:
    old = Config(provider_aliases={"fast": AliasSpec("default", "m")})
    new = Config(classifiers={"wake": ClassifierSettings("fast")})
    said = "\n".join(setting_lines(old, new))
    assert "classifiers.wake.model still names it" in said


def test_a_key_only_ever_reads_as_changed() -> None:
    old = Config(
        openrouter_api_key="sk-old-main",
        typesafe_api_key="",
        provider_backends={"b": BackendSpec("https://one", "sk-old-backend")},
    )
    new = Config(
        openrouter_api_key="sk-new-main",
        typesafe_api_key="ts-new",
        provider_backends={"b": BackendSpec("https://one", "sk-new-backend")},
    )
    said = "\n".join(setting_lines(old, new))
    assert 'provider_backends."b".api_key: changed: check this one' in said
    assert "openrouter_api_key: changed: check this one" in said
    assert "typesafe.api_key: changed: check this one" in said
    assert "sk-" not in said and "ts-new" not in said and "->" not in said
    # A backend that comes or goes is shown without its key too.
    said = "\n".join([*setting_lines(Config(), new), *setting_lines(new, Config())])
    assert "sk-" not in said
    assert "sk-new" not in repr(new) and "ts-new" not in repr(new)


def test_an_address_is_masked_and_an_alias_says_both_hosts() -> None:
    backends = {"b": BackendSpec("https://me:pw@two/v1?token=abc", "k")}
    old = Config(provider_aliases={"x": AliasSpec("default", "m")})
    new = Config(
        provider_aliases={"x": AliasSpec("b", "m")}, provider_backends=backends
    )
    said = "\n".join(setting_lines(old, new, [("cli:t", "x")]))
    assert "pw" not in said and "abc" not in said
    assert '"https://openrouter.ai/api/v1" -> "https://…@two/v1?token=…"' in said
    assert 'chats on it: "cli:t"' in said


def test_a_removed_alias_names_its_chats_and_what_still_names_it() -> None:
    old = Config(provider_aliases={"fast": AliasSpec("default", "m")})
    new = Config(models={"default": "a/b", "downgrade": "fast"})
    said = setting_lines(old, new, [("cli:t", "fast")])
    [alias] = [line for line in said if line.startswith("provider_aliases")]
    assert 'chats on it use the default model until it is back: "cli:t"' in alias
    assert "models.downgrade still names it" in alias
    [line] = setting_lines(old, Config())
    assert "until it is back: none now" in line
    # An entry that only holds a model's settings renames nothing.
    own = Config(provider_aliases={"a/b": AliasSpec("default", "a/b", effort="off")})
    [line] = setting_lines(own, Config(), [("cli:t", "a/b")])
    assert line.endswith("check this one")


def test_a_downgrade_that_goes_says_turns_over_the_budget_are_refused() -> None:
    fast = {"fast": AliasSpec("default", "m")}
    both = {"default": "a/b", "downgrade": "fast"}
    refused = "turns over the budget are then refused"
    assert refused in lines({"models": both}, {"models": {"default": "a/b"}})
    said = setting_lines(
        Config(provider_aliases=fast, models=both), Config(models=both)
    )
    assert refused in "\n".join(said)
    # One a backend takes by that name goes on.
    named = {"a/x": AliasSpec("default", "m")}
    models = {"default": "a/b", "downgrade": "a/x"}
    said = setting_lines(
        Config(provider_aliases=named, models=models), Config(models=models)
    )
    assert refused not in "\n".join(said)
    assert refused not in lines(
        {"models": both}, {"models": {**both, "downgrade": "c/d"}}
    )


def test_a_removed_default_backend_says_where_chats_go_and_which_key() -> None:
    near = BackendSpec("https://near/v1", "sk-near", key_source="secrets/near")
    old = Config(provider_backends={"default": near}, openrouter_api_key="sk-or")
    new = Config(openrouter_api_key="sk-or")
    [line] = setting_lines(old, new)
    assert line.endswith(
        'chats are sent there: "https://near/v1" -> "https://openrouter.ai/api/v1", '
        "with the key from openrouter_api_key"
    )
    said = setting_lines(old, Config())
    assert any(line.endswith(", with no key") for line in said)


@pytest.mark.parametrize(
    "key,source,said",
    [
        ("sk-two", "secrets/two", "changed, now from secrets/two"),
        ("sk-two", "env var TWO_KEY", "changed, now from env var TWO_KEY"),
        ("", "", "changed, now with no key"),
        ("sk-two", "env var ONE_KEY", "changed"),
    ],
)
def test_a_backend_that_switches_its_key_source_names_the_new_one(
    key: str, source: str, said: str
) -> None:
    def backend(key: str, source: str) -> Config:
        spec = BackendSpec("https://one", key, key_source=source)
        return Config(provider_backends={"b": spec})

    was = backend("sk-one", "env var ONE_KEY")
    [line] = setting_lines(was, backend(key, source))
    assert line.startswith(f'provider_backends."b".api_key: {said}: check this one')
    assert "sk-" not in line


def test_a_new_or_moved_backend_names_where_its_key_comes_from() -> None:
    def backend(url: str, key: str, source: str) -> Config:
        spec = BackendSpec(url, key, key_source=source)
        return Config(provider_backends={"b": spec})

    keyed = backend("https://one", "sk-one", "env var ONE_KEY")
    [line] = setting_lines(Config(), keyed)
    assert line.endswith("chats are sent there, with the key from env var ONE_KEY")
    moved = backend("https://two", "sk-one", "env var ONE_KEY")
    [line] = setting_lines(keyed, moved)
    assert line.endswith("chats are sent there, with the key from env var ONE_KEY")
    [line] = setting_lines(Config(), backend("https://one", "", ""))
    assert line.endswith("chats are sent there, with no key")


def test_with_profiles_the_keys_that_repeat_the_default_one_are_left_out() -> None:
    profiles = {"a": ProfileSpec("m/one", "low", 100)}
    new = Config(
        model_profiles=profiles,
        default_profile="a",
        models={"default": "m/one"},
        default_effort="low",
        compaction_limit=100,
        profile_notices=("a notice",),
    )
    said = setting_lines(Config(), new)
    assert said == [
        'model_profiles."a": unset -> '
        '{"model": "m/one", "effort": "low", "autocompact": 100}: check this one',
        'default_profile: "" -> "a": check this one',
        "a notice",
    ]
