"""``model_profiles`` in config.yaml: what loads, what is told, what is written."""

from pathlib import Path

import pytest

from chief.config import (
    Config,
    ConfigError,
    ProfileSpec,
    edit_model_profiles,
    load_config,
    load_raw,
    save_default_profile,
)

GOOD = """\
model_profiles:
  Deep: {model: big/model, effort: high, autocompact: 0.5}
  Cheap: {model: small/model}
default_profile: Deep
"""


def load(tmp_path: Path, text: str) -> tuple[Config, Path]:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return load_config(path), path


def test_profiles_load_and_the_default_ones_values_are_mirrored(
    tmp_path: Path,
) -> None:
    config, _ = load(tmp_path, GOOD)

    profiles, default = config.profiles()
    assert default == "Deep"
    assert profiles["Cheap"] == ProfileSpec("small/model")
    assert (config.default_model, config.default_effort) == ("big/model", "high")
    assert config.compaction_limit == 0.5
    assert config.profile_notices == ()


def test_without_profiles_the_old_keys_are_one(tmp_path: Path) -> None:
    config, _ = load(tmp_path, "models: {default: a/b, default_effort: low}\n")

    profiles, default = config.profiles()
    assert profiles[default] == ProfileSpec("a/b", "low", 0)


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("Bad: nope", id="not-a-mapping"),
        pytest.param("Bad: {effort: low}", id="no-model"),
        pytest.param("Bad: {model: a/b, effort: true}", id="effort-true"),
        pytest.param("Bad: {model: a/b, autocompact: 100k}", id="bad-limit"),
        pytest.param("Bad: {model: a/b, efort: low}", id="unknown-key"),
        pytest.param("haiku: {model: a/b}", id="an-aliases-name"),
        pytest.param("a/b: {model: a/b}", id="a-model-ids-name"),
        pytest.param("default: {model: a/b}", id="the-reset-word"),
        pytest.param("small: {model: small}", id="its-own-models-name"),
    ],
)
def test_a_broken_entry_is_left_out_and_told(tmp_path: Path, entry: str) -> None:
    text = (
        "provider_aliases:\n  haiku: {backend: default, model: x/haiku}\n"
        f"model_profiles:\n  Good: {{model: a/b}}\n  {entry}\ndefault_profile: Good\n"
    )

    config, _ = load(tmp_path, text)

    assert list(config.profiles()[0]) == ["Good"]
    assert len(config.profile_notices) == 1
    assert entry.split(":")[0] in config.profile_notices[0]


@pytest.mark.parametrize("named", ["", "default_profile: Gone\n"])
def test_a_missing_default_takes_the_first_and_says_so(
    tmp_path: Path, named: str
) -> None:
    config, _ = load(tmp_path, f"model_profiles:\n  One: {{model: a/b}}\n{named}")

    assert config.profiles()[1] == "One" and config.default_model == "a/b"
    assert "default_profile" in config.profile_notices[0]


@pytest.mark.parametrize("block", ["model_profiles: 3\n", "model_profiles: {X: 1}\n"])
def test_profiles_that_are_all_broken_leave_the_old_keys_in_use(
    tmp_path: Path, block: str
) -> None:
    config, _ = load(tmp_path, f"models: {{default: a/b}}\n{block}")

    assert config.default_model == "a/b"
    assert config.profile_notices


def test_the_old_keys_are_ignored_beside_profiles_and_told(tmp_path: Path) -> None:
    old = (
        "models: {default: old/model, default_effort: max}\n"
        "compaction: {limit: 5000, ratio: 0.7}\n"
    )

    config, _ = load(tmp_path, GOOD + old)

    assert (config.default_model, config.default_effort) == ("big/model", "high")
    assert (config.compaction_limit, config.compaction_ratio) == (0.5, 0.40)
    [notice] = config.profile_notices
    for key in (
        "models.default",
        "models.default_effort",
        "compaction.limit",
        "compaction.ratio",
    ):
        assert key in notice
    assert "profile" in notice


def test_saving_writes_only_what_changed(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(GOOD)

    save_default_profile("Deep", ProfileSpec("other/model", None, 0), ("model",), path)

    assert load_raw(path)["model_profiles"]["Deep"] == {
        "model": "other/model",
        "effort": "high",
        "autocompact": 0.5,
    }


def test_the_first_save_makes_the_profile_and_drops_the_old_keys(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "# mine\nmodels:\n  default: a/b  # the one\n  default_effort: low\n"
        "  downgrade: c/d\ncompaction:\n  limit: 5000\n  keep_chat: 3\n"
    )

    spec = ProfileSpec("a/b", "low", 5000)
    save_default_profile("Everyday", spec, (), path)

    raw = load_raw(path)
    assert raw["default_profile"] == "Everyday"
    assert raw["models"] == {"downgrade": "c/d"}
    assert raw["compaction"] == {"keep_chat": 3}
    assert "# mine" in path.read_text()
    assert load_config(path).profile_notices == ()


def test_when_no_profile_works_the_notice_says_what_runs_instead(
    tmp_path: Path,
) -> None:
    config, _ = load(tmp_path, "model_profiles:\n  Everyday: {model: a/b, efort: x}\n")

    said = config.profile_notices[-1]
    assert config.default_model in said
    assert "300000 tokens" in said and "effort" in said


@pytest.mark.parametrize("entry", ["{model: a/b, efort: low}", "nope", "{effort: low}"])
def test_a_save_into_a_broken_entry_is_refused(tmp_path: Path, entry: str) -> None:
    path = tmp_path / "config.yaml"
    text = f"model_profiles:\n  Everyday: {entry}\n"
    path.write_text(text)

    with pytest.raises(ConfigError, match="Everyday"):
        spec = ProfileSpec("a/b", "high")
        save_default_profile("Everyday", spec, ("effort",), path)

    assert path.read_text() == text


NOTED = """\
model_profiles:
  # the careful one
  Deep: {model: big/model, effort: high, autocompact: 0.5}
  Cheap: {model: small/model}  # for errands
default_profile: Deep
"""


def test_a_renamed_profile_keeps_its_place_and_comments(tmp_path: Path) -> None:
    config, path = load(tmp_path, NOTED)

    edit_model_profiles(
        {"Deep": {"effort": "low"}},
        renamed=("Deep", "Deeper"),
        default="Deeper",
        path=path,
    )

    config = load_config(path)
    assert list(config.model_profiles) == ["Deeper", "Cheap"]
    assert config.model_profiles["Deeper"] == ProfileSpec("big/model", "low", 0.5)
    assert config.default_profile == "Deeper"
    text = path.read_text()
    assert "# the careful one" in text and "# for errands" in text


def test_a_profile_is_copied_and_removed(tmp_path: Path) -> None:
    _, path = load(tmp_path, NOTED)

    edit_model_profiles({"Deep 2": {}}, copied="Deep", path=path)
    edit_model_profiles({"Cheap": None}, path=path)

    profiles = load_config(path).model_profiles
    assert list(profiles) == ["Deep", "Deep 2"]
    assert profiles["Deep 2"] == profiles["Deep"]


@pytest.mark.parametrize(
    ("entries", "renamed"),
    [
        ({"Cheap": {"model": None}}, None),  # the entry would no longer work
        ({}, ("Cheap", "big/model")),  # nor would one with a model's name
    ],
)
def test_an_edit_that_would_lose_a_profile_is_refused(
    tmp_path: Path,
    entries: dict[str, dict[str, object]],
    renamed: tuple[str, str] | None,
) -> None:
    _, path = load(tmp_path, NOTED)

    with pytest.raises(ConfigError):
        edit_model_profiles(entries, renamed=renamed, path=path)

    assert path.read_text() == NOTED


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  # mine\n  default: a/b\n",
        "compaction:\n  # mine\n  limit: 5000\nlog_level: INFO\n",
        "models:  # mine\n  default: a/b  # theirs\n  # low\n  default_effort: low\n",
    ],
)
def test_a_block_the_first_save_empties_goes_and_keeps_its_comments(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)

    save_default_profile("Everyday", ProfileSpec("a/b"), (), path)

    raw, written = load_raw(path), path.read_text()
    assert "models" not in raw and "compaction" not in raw
    for comment in [
        line[line.index("#") :] for line in text.split("\n") if "#" in line
    ]:
        assert comment in written


def test_a_default_named_by_a_bare_number_finds_that_profile(tmp_path: Path) -> None:
    text = "model_profiles:\n  One: {model: a/b}\n  '2': {model: c/d}\n"

    config, _ = load(tmp_path, f"{text}default_profile: 2\n")

    assert config.profiles()[1] == "2" and config.default_model == "c/d"
    assert config.profile_notices == ()


@pytest.mark.parametrize("named", ["[One]", "{One: x}"])
def test_a_default_that_is_no_name_is_told_and_never_stops_the_load(
    tmp_path: Path, named: str
) -> None:
    text = f"model_profiles:\n  One: {{model: a/b}}\ndefault_profile: {named}\n"

    config, _ = load(tmp_path, text)

    assert config.profiles()[1] == "One"
    assert "default_profile" in config.profile_notices[0]
