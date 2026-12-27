"""Config loading: defaults, yaml, env overrides, secret file fallback, and the
deterministic config-writer (``merge_config`` / ``config_apply``)."""

import os
import re
import traceback
from datetime import date
from pathlib import Path

import pytest
import yaml

from chief.config import (
    AliasSpec,
    AlwaysScope,
    Config,
    ConfigError,
    ToolProfile,
    load_config,
    load_raw,
    merge_config,
)
from chief.config.schema import DEFAULT_UPDATE_SOURCE
from chief.config.write import set_dedicated_mode, turn_off
from chief.config_apply import main as config_apply_main
from chief.home import code_dir

TEMPLATE = Path(__file__).parents[2] / "config.default.yaml"


def test_defaults_when_no_file(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.default_model
    assert config.max_concurrent_sessions == 10


def test_gate_always_ask_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("gate: {always_ask: [vault_rotate]}\n")
    assert load_config(path).gate_always_ask == ("vault_rotate",)


def test_gate_always_scope_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "gate: {always_scope: {t: [item, command], p: {hook: playwright}}}\n"
    )
    assert load_config(path).gate_always_scope == {
        "t": AlwaysScope(args=("item", "command")),
        "p": AlwaysScope(hook="playwright"),
    }


@pytest.mark.parametrize(
    "scope",
    ["[]", "{hook: ''}", "{other: x}", "3", "{hook: a, other: x}", "[1]", "item"],
)
def test_a_bad_always_scope_is_refused(tmp_path: Path, scope: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"gate: {{always_scope: {{t: {scope}}}}}\n")
    with pytest.raises(ConfigError, match="gate.always_scope.t"):
        load_config(path)


def test_shell_timeout_defaults_to_20s(tmp_path: Path) -> None:
    # A short default keeps a hung command from stalling the daemon for minutes; the
    # agent can still pass a larger per-call `timeout` for genuinely slow work.
    config = load_config(tmp_path / "missing.yaml")
    assert config.shell_timeout_seconds == 20.0


def test_shell_timeout_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("shell:\n  timeout_seconds: 45\n")
    assert load_config(path).shell_timeout_seconds == 45.0


def test_shell_network_lists(tmp_path: Path) -> None:
    missing = load_config(tmp_path / "missing.yaml")
    assert missing.shell_network_commands == missing.shell_network_errors == ()
    path = tmp_path / "config.yaml"
    path.write_text("shell:\n  network_commands: [rsync]\n  network_errors: [boom]\n")
    config = load_config(path)
    assert config.shell_network_commands == ("rsync",)
    assert config.shell_network_errors == ("boom",)


def test_yaml_values_override_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "models:\n  default: test/model\n"
        "db_path: /tmp/x.db\nmax_concurrent_sessions: 2\n"
    )
    config = load_config(path)
    assert config.default_model == "test/model"
    assert config.db_path == Path("/tmp/x.db")
    assert config.max_concurrent_sessions == 2


def test_env_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("db_path: /tmp/from_yaml.db\n")
    monkeypatch.setenv("CHIEF_DB_PATH", "/tmp/from_env.db")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-env")
    config = load_config(path)
    assert config.db_path == Path("/tmp/from_env.db")
    assert config.openrouter_api_key == "sk-env"


def test_typesafe_key_resolves_secret_then_env_and_block_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "typesafe_api_key").write_text("ts-secret\n")
    config = load_config(tmp_path / "missing.yaml")
    assert config.typesafe_api_key == "ts-secret"
    assert config.typesafe_screen_threshold == 0.85
    assert config.typesafe_model == "jev-latest"
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-env")
    assert load_config(tmp_path / "missing.yaml").typesafe_api_key == "ts-env"


def test_typesafe_block_overrides_and_threshold_is_clamped(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("typesafe:\n  screen_threshold: 0.7\n  timeout_s: 4\n")
    config = load_config(path)
    assert config.typesafe_screen_threshold == 0.7
    assert config.typesafe_timeout_s == 4.0
    assert config.typesafe_screen_tools == ("shell", "spawn_agent", "mcp_*")
    path.write_text("typesafe:\n  screen_tools: ['mcp_google-workspace_*']\n")
    assert load_config(path).typesafe_screen_tools == ("mcp_google-workspace_*",)
    path.write_text("typesafe:\n  screen_threshold: 0\n")
    with pytest.raises(ConfigError, match="typesafe.screen_threshold"):
        load_config(path)


def test_provider_base_url_defaults_to_openrouter(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.provider_base_url == "https://openrouter.ai/api/v1"


def test_provider_base_url_override_for_local_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pointing the base_url at a local OpenAI-compatible server (e.g. the
    # claude-code-openai-server subscription proxy) is the whole integration.
    path = tmp_path / "config.yaml"
    path.write_text("provider_base_url: http://127.0.0.1:8000/v1\n")
    config = load_config(path)
    assert config.provider_base_url == "http://127.0.0.1:8000/v1"
    monkeypatch.setenv("CHIEF_PROVIDER_BASE_URL", "http://127.0.0.1:9999/v1")
    assert load_config(path).provider_base_url == "http://127.0.0.1:9999/v1"


def test_extra_model_roles_survive_alongside_default(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: test/model\n  compaction: test/cheap\n")
    config = load_config(path)
    assert config.models["compaction"] == "test/cheap"
    assert config.default_model == "test/model"


def test_provider_backends_and_aliases_default_empty(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.provider_backends == {}
    assert config.provider_aliases == {}


def _write_routing_config(path: Path) -> None:
    path.write_text(
        "provider_backends:\n"
        "  proxy:\n"
        "    base_url: http://127.0.0.1:8000/v1\n"
        "    api_key_env: PROXY_KEY\n"
        "    api_key_secret: proxy_api_key\n"
        "provider_aliases:\n"
        "  opus: {backend: proxy, model: claude-opus-4-8}\n"
    )


def test_provider_backend_key_resolves_secret_then_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "proxy_api_key").write_text("from-secret\n")
    _write_routing_config(tmp_path / "config.yaml")

    config = load_config(tmp_path / "config.yaml")
    backend = config.provider_backends["proxy"]
    assert backend.base_url == "http://127.0.0.1:8000/v1"
    # Env var unset -> falls back to the secret file.
    assert backend.api_key == "from-secret"
    assert config.provider_aliases["opus"] == AliasSpec(
        backend="proxy", model="claude-opus-4-8"
    )

    # Env var, when set, wins over the secret file.
    monkeypatch.setenv("PROXY_KEY", "from-env")
    reloaded = load_config(tmp_path / "config.yaml")
    assert reloaded.provider_backends["proxy"].api_key == "from-env"


def test_anthropic_backend_kind_defaults_its_base_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    (tmp_path / "config.yaml").write_text(
        "provider_backends:\n"
        "  anthropic:\n"
        "    kind: anthropic\n"
        "    api_key_env: ANTHROPIC_API_KEY\n"
    )
    backend = load_config(tmp_path / "config.yaml").provider_backends["anthropic"]
    assert backend.kind == "anthropic"
    assert backend.base_url == "https://api.anthropic.com/v1"
    assert backend.api_key == "sk-ant"


def test_backend_kind_defaults_to_openai(tmp_path: Path) -> None:
    _write_routing_config(tmp_path / "config.yaml")
    backend = load_config(tmp_path / "config.yaml").provider_backends["proxy"]
    assert backend.kind == "openai"


def test_unknown_backend_kind_fails_boot(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "provider_backends:\n  x: {kind: gemini, base_url: http://h}\n"
    )
    with pytest.raises(ConfigError, match="kind.*gemini"):
        load_config(tmp_path / "config.yaml")


def test_openai_backend_without_base_url_fails_boot(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("provider_backends:\n  x: {}\n")
    with pytest.raises(ConfigError, match="base_url"):
        load_config(tmp_path / "config.yaml")


def test_legacy_backend_sampling_keys_are_ignored_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A box's config still carries these from an old on-box edit; sampling now
    # lives on each alias, and an unknown key must never fail the boot.
    (tmp_path / "config.yaml").write_text(
        "provider_backends:\n"
        "  proxy: {base_url: http://h/v1, send_temperature: false,"
        " reasoning_effort: high}\n"
        "  other: {base_url: http://o/v1, reasoning_effort: low}\n"
    )
    config = load_config(tmp_path / "config.yaml")
    assert config.provider_backends["proxy"].base_url == "http://h/v1"
    warned = [r for r in caplog.records if "no longer" in r.getMessage()]
    assert len(warned) == 1
    named = (
        "proxy.send_temperature",
        "proxy.reasoning_effort",
        "other.reasoning_effort",
    )
    assert all(key in warned[0].getMessage() for key in named)


def test_alias_effort_and_temperature_default_to_unset_and_sent(
    tmp_path: Path,
) -> None:
    _write_routing_config(tmp_path / "config.yaml")
    alias = load_config(tmp_path / "config.yaml").provider_aliases["opus"]
    assert (alias.effort, alias.temperature) == (None, True)


@pytest.mark.parametrize("written", ["off", "Off", "no", "false", "'off'", "'OFF'"])
def test_alias_off_reads_as_off_however_yaml_types_it(
    tmp_path: Path, written: str
) -> None:
    # YAML 1.1 reads a bare off/no as False, which is what the owner meant.
    (tmp_path / "config.yaml").write_text(
        "provider_aliases:\n"
        f"  glm: {{backend: default, model: z/glm-4, effort: {written},"
        f" temperature: {written}}}\n"
    )
    alias = load_config(tmp_path / "config.yaml").provider_aliases["glm"]
    assert alias.effort == "off"
    assert alias.temperature is False


def test_alias_effort_level_is_passed_through_unvalidated(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "provider_aliases:\n  opus: {backend: proxy, model: m, effort: xhigh}\n"
    )
    assert load_config(tmp_path / "config.yaml").provider_aliases["opus"].effort == (
        "xhigh"
    )


def test_alias_effort_on_names_no_level(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "provider_aliases:\n  opus: {backend: proxy, model: m, effort: on}\n"
    )
    with pytest.raises(ConfigError, match=r"provider_aliases\.opus\.effort"):
        load_config(tmp_path / "config.yaml")


def test_owner_handles_bare_numeric_scalar_raises_clear_error(
    tmp_path: Path,
) -> None:
    """The exact mini boot-loop: a bare ``+1...`` handle parses as a YAML int
    (dropping the ``+``). Old code hit ``tuple(int)`` and crashed deep in boot.
    Coercing it would scope to the wrong chat, so raise an actionable error.
    """
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  owner_handles: +15551234567\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_owner_handles_single_string_coerces_to_tuple(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  owner_handles: '+1'\n")
    assert load_config(path).imessage_owner_handles == ("+1",)


def test_owner_handles_list_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  owner_handles:\n    - '+1'\n    - '+2'\n")
    assert load_config(path).imessage_owner_handles == ("+1", "+2")
    empty = tmp_path / "empty.yaml"
    empty.write_text("imessage:\n  enabled: true\n")
    assert load_config(empty).imessage_owner_handles == ()


def test_owner_handles_bad_shape_raises_config_error(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  owner_handles:\n    a: 1\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_hooks_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.hooks_timeout_seconds == 10.0
    assert config.hooks_disabled == ()


def test_hooks_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("hooks:\n  timeout_seconds: 3\n  disabled: [foo]\n")
    config = load_config(path)
    assert config.hooks_timeout_seconds == 3.0
    assert config.hooks_disabled == ("foo",)


def test_compaction_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.compaction_ratio == 0.40
    assert config.compaction_keep_chat == 10
    assert config.compaction_keep_recent == 20
    assert config.compaction_trim_tool_tokens == 1000
    assert config.compaction_prompt_file == code_dir() / "prompts/compaction.md"
    assert config.compaction_note_max_tokens == 7500
    assert config.compaction_idle_default_s == 3600
    assert config.compaction_idle_global_s == 0  # idle compaction is off
    assert config.compaction_default_window == 60_000
    assert config.compaction_windows == {}


def test_compaction_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "compaction:\n"
        "  ratio: 0.8\n"
        "  keep_recent: 10\n"
        "  default_window: 100000\n"
        "  windows:\n"
        "    anthropic/claude-opus-4: 200000\n"
        "    opus: 200000\n"
    )
    config = load_config(path)
    assert config.compaction_ratio == 0.8
    assert config.compaction_keep_recent == 10
    assert config.compaction_default_window == 100_000
    assert config.compaction_windows == {
        "anthropic/claude-opus-4": 200_000,
        "opus": 200_000,
    }


def test_compaction_keep_rules_override(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "compaction:\n  keep_chat: 4\n  keep_recent: 8\n  trim_tool_tokens: 200\n"
        "  prompt_file: mine.md\n  note_max_tokens: 3000\n"
    )
    config = load_config(path)
    assert (config.compaction_keep_chat, config.compaction_keep_recent) == (4, 8)
    assert config.compaction_trim_tool_tokens == 200
    assert config.compaction_prompt_file == Path("mine.md")
    assert config.compaction_note_max_tokens == 3000


def test_compaction_keep_rules_must_be_positive(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    for block, match in (
        ("keep_chat: 0", "compaction.keep_chat"),
        ("keep_recent: -1", "compaction.keep_recent"),
        ("trim_tool_tokens: 0", "compaction.trim_tool_tokens"),
        ("note_max_tokens: 0", "compaction.note_max_tokens"),
    ):
        path.write_text(f"compaction:\n  {block}\n")
        with pytest.raises(ConfigError, match=match):
            load_config(path)


def test_a_keep_recent_below_keep_chat_is_raised_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An old config's keep_recent: 7 must not stop the daemon booting.
    path = tmp_path / "config.yaml"
    path.write_text("compaction:\n  keep_recent: 7\n")
    config = load_config(path)
    assert (config.compaction_keep_chat, config.compaction_keep_recent) == (10, 10)
    assert "keep_recent" in caplog.text


def test_an_old_layouts_paths_are_warned_about_by_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A config carried into the instance names paths that now live in the code
    # dir; without a warning the bundled packages and compaction just vanish.
    monkeypatch.delenv("CHIEF_PACKAGES_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(
        "packages_dir: packages\ncompaction:\n  prompt_file: prompts/compaction.md\n"
    )
    load_config(path)
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [m.split(" ")[0] for m in warned] == [
        "packages_dir",
        "compaction.prompt_file",
    ]
    assert all("delete" in m for m in warned)


def test_the_shipped_paths_draw_no_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    load_config(tmp_path / "missing.yaml")
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_idle_compaction_keys_override_and_validate(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("compaction:\n  idle_default_s: 600\n  idle_global_s: 7200\n")
    config = load_config(path)
    assert (config.compaction_idle_default_s, config.compaction_idle_global_s) == (
        600,
        7200,
    )
    path.write_text("compaction:\n  idle_global_s: 0\n")  # 0 means off: allowed
    assert load_config(path).compaction_idle_global_s == 0
    for block, match in (
        ("idle_global_s: -1", "compaction.idle_global_s"),
        ("idle_default_s: -1", "compaction.idle_default_s"),
    ):
        path.write_text(f"compaction:\n  {block}\n")
        with pytest.raises(ConfigError, match=match):
            load_config(path)


def test_compaction_ratio_out_of_range_raises(tmp_path: Path) -> None:
    for bad in ("0", "1.5", "-0.2"):
        path = tmp_path / "config.yaml"
        path.write_text(f"compaction:\n  ratio: {bad}\n")
        with pytest.raises(ConfigError, match="compaction.ratio"):
            load_config(path)


def test_load_raw_missing_path_is_empty(tmp_path: Path) -> None:
    assert load_raw(tmp_path / "missing.yaml") == {}


def test_load_raw_reads_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 9\n")
    assert load_raw(path) == {"web_port": 9}


def test_temperature_defaults_to_zero(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.yaml").temperature == 0.0


def test_temperature_override_and_not_leaked_into_models(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: test/model\n  temperature: 0.7\n")
    config = load_config(path)
    assert config.temperature == 0.7
    assert config.default_model == "test/model"
    assert "temperature" not in config.models


def test_default_classifier_role_survives_alongside_default(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "models:\n  default: test/model\n  default_classifier: test/cheap\n"
    )
    config = load_config(path)
    assert config.models["default_classifier"] == "test/cheap"
    assert config.default_model == "test/model"


def test_classifiers_dir_default_and_override(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.yaml").classifiers_dir == Path("classifiers")
    path = tmp_path / "config.yaml"
    path.write_text("classifiers_dir: custom/dir\n")
    assert load_config(path).classifiers_dir == Path("custom/dir")


def test_merge_config_creates_and_deep_merges(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    merge_config({"imessage": {"enabled": True}}, path)
    merge_config({"imessage": {"owner_handles": ["+1"]}, "web_port": 9}, path)
    loaded = yaml.safe_load(path.read_text())
    assert loaded == {
        "imessage": {"enabled": True, "owner_handles": ["+1"]},
        "web_port": 9,
    }


def test_config_apply_parses_dotted_yaml_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config_apply_main(["imessage.enabled=true", 'imessage.owner_handles=["+1","+2"]'])
    loaded = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert loaded == {"imessage": {"enabled": True, "owner_handles": ["+1", "+2"]}}


def test_config_apply_writes_settings_valid_only_together_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dedicated mode refuses owner_db_path without self_handles: written one at
    # a time, the first would fail validation.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("imessage:\n  mode: dedicated\n")
    config_apply_main(
        [
            "imessage.owner_db_path=/Users/owner/Library/Messages/chat.db",
            'imessage.self_handles=["chief@example.com"]',
        ]
    )
    config = load_config(tmp_path / "config.yaml")
    assert config.imessage_owner_db_path == Path(
        "/Users/owner/Library/Messages/chat.db"
    )
    assert config.imessage_self_handles == ("chief@example.com",)


def test_load_raw_rejects_duplicate_top_level_keys(tmp_path: Path) -> None:
    # PyYAML's silent last-wins let a triple-appended config block pass every
    # check in prod (audit H5) — the strict loader fails the second copy.
    path = tmp_path / "config.yaml"
    path.write_text(
        "obsidian_memory:\n  ambient_n: 3\nobsidian_memory:\n  ambient_n: 3\n"
    )
    with pytest.raises(ConfigError, match="duplicate key 'obsidian_memory'"):
        load_raw(path)


def test_load_raw_rejects_duplicate_nested_keys(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: a\n  default: b\n")
    with pytest.raises(ConfigError, match="duplicate key 'default'"):
        load_raw(path)


def test_merge_config_keeps_the_file_inode(tmp_path: Path) -> None:
    # The shell sandbox binds this inode read-only; a rename would free the new one.
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 8130\n")
    inode = path.stat().st_ino
    merge_config({"web_port": 9}, path)
    assert path.stat().st_ino == inode
    assert load_config(path).web_port == 9


def test_merge_config_refuses_a_duplicated_base(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("block: {a: 1}\nblock: {a: 2}\n")
    with pytest.raises(ConfigError, match="duplicate key"):
        merge_config({"other": True}, path)


def _comment_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith("#")]


def test_merge_config_keeps_every_comment(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(TEMPLATE.read_text())
    merge_config(
        {"imessage": {"enabled": True, "self_handles": ["+15550001111"]}, "web": 9},
        path,
    )
    merged = path.read_text()
    assert _comment_lines(merged) == _comment_lines(TEMPLATE.read_text())
    loaded = yaml.safe_load(merged)
    assert loaded["imessage"]["enabled"] is True
    assert loaded["imessage"]["self_handles"] == ["+15550001111"]
    assert loaded["web"] == 9


def test_merge_config_writes_a_string_back_as_a_string(tmp_path: Path) -> None:
    # The loader reads YAML 1.1, where a bare off or 9:30 is a bool or an int.
    path = tmp_path / "config.yaml"
    merge_config({"pkg": {"mode": "off", "at": "9:30", "n": 3}}, path)
    assert yaml.safe_load(path.read_text())["pkg"] == {
        "mode": "off",
        "at": "9:30",
        "n": 3,
    }


def test_merge_config_refuses_a_write_that_would_not_load(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 8130  # kept\n")
    with pytest.raises(ConfigError, match="web_port"):
        merge_config({"web_port": "eighty"}, path)
    assert path.read_text() == "web_port: 8130  # kept\n"
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]


def test_merge_config_keeps_a_file_of_only_comments(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("# chief config\n# nothing set yet")
    merge_config({"web_port": 9}, path)
    assert path.read_text() == "# chief config\n# nothing set yet\nweb_port: 9\n"


def test_merge_config_writes_through_a_symlinked_config(tmp_path: Path) -> None:
    # A config.yaml linked in from elsewhere stays a link; its target changes.
    target = tmp_path / "dotfiles" / "chief.yaml"
    target.parent.mkdir()
    target.write_text("web_port: 8130  # kept\n")
    link = tmp_path / "config.yaml"
    link.symlink_to(target)
    merge_config({"web_port": 9000}, link)
    assert link.is_symlink()
    assert target.read_text() == "web_port: 9000  # kept\n"


def test_merge_config_refuses_a_file_that_is_not_a_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- web_port\n")
    with pytest.raises(ConfigError, match="mapping"):
        merge_config({"web_port": 9}, path)
    assert path.read_text() == "- web_port\n"


def test_merge_config_keeps_the_file_mode(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 1\n")
    path.chmod(0o640)
    merge_config({"web_port": 2}, path)
    assert path.stat().st_mode & 0o777 == 0o640


TODAY = date(2026, 12, 1)


def test_turn_off_marks_a_flow_alias_and_keeps_its_comments(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "provider_aliases:\n"
        "  opus: {backend: proxy, model: claude-opus-4-8}  # via the proxy\n"
        "  # haiku is native\n"
        "  haiku: {backend: anthropic, model: claude-haiku-5-5}\n"
    )
    assert turn_off(path, "opus", "effort", "proxy", "claude-opus-4-8", TODAY)
    text = path.read_text()
    assert "# via the proxy; auto: provider rejected effort (2026-12-01)" in text
    assert "\n  # haiku is native\n  haiku:" in text
    alias = load_config(path).provider_aliases["opus"]
    assert alias == AliasSpec(backend="proxy", model="claude-opus-4-8", effort="off")


def test_turn_off_in_a_block_alias_leaves_the_next_comments_in_place(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "provider_aliases:\n"
        "  opus:\n"
        "    backend: proxy\n"
        "    model: claude-opus-4-8\n"
        "\n"
        "# The database, below.\n"
        "db_path: data/chief.db\n"
    )
    assert turn_off(path, "opus", "temperature", "proxy", "claude-opus-4-8", TODAY)
    text = path.read_text()
    assert "temperature: off  # auto: provider rejected temperature (2026-12-01)" in (
        text
    )
    assert text.endswith("\n\n# The database, below.\ndb_path: data/chief.db\n")
    assert load_config(path).provider_aliases["opus"].temperature is False


def test_turn_off_adds_to_an_existing_comment_on_the_setting(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "provider_aliases:\n"
        "  opus:\n"
        "    backend: proxy\n"
        "    effort: xhigh  # set by hand\n"
        "    model: claude-opus-4-8\n"
    )
    assert turn_off(path, "opus", "effort", "proxy", "claude-opus-4-8", TODAY)
    assert "# set by hand; auto: provider rejected effort (2026-12-01)" in (
        path.read_text()
    )
    assert load_config(path).provider_aliases["opus"].effort == "off"


def test_turn_off_creates_an_alias_for_an_unaliased_model(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    template = TEMPLATE.read_text()
    path.write_text(template)
    assert turn_off(path, "z/glm-4", "effort", "default", "z/glm-4", TODAY)
    assert path.read_text().startswith(template)
    assert load_config(path).provider_aliases["z/glm-4"] == AliasSpec(
        backend="default", model="z/glm-4", effort="off"
    )


def test_turn_off_leaves_a_config_that_would_not_load_untouched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: eighty\n")
    assert not turn_off(path, "opus", "effort", "proxy", "m", TODAY)
    assert path.read_text() == "web_port: eighty\n"
    assert "web_port" in caplog.text


def test_update_autonomy_defaults_to_asking_before_resolving(tmp_path: Path) -> None:
    config = load_config(tmp_path / "none.yaml")
    assert config.update_autonomy == "clean-only"
    assert config.update_schedule == ""


def test_update_autonomy_accepts_the_three_values(tmp_path: Path) -> None:
    for value in ("off", "clean-only", "full"):
        path = tmp_path / f"{value}.yaml"
        path.write_text(f"update:\n  autonomy: '{value}'\n  schedule: '0 9 * * *'\n")
        config = load_config(path)
        assert config.update_autonomy == value
        assert config.update_schedule == "0 9 * * *"


def test_bare_off_survives_yamls_boolean_reading(tmp_path: Path) -> None:
    """YAML 1.1 turns a bare `off` into False — which is what was meant."""
    path = tmp_path / "config.yaml"
    path.write_text("update:\n  autonomy: off\n")
    assert load_config(path).update_autonomy == "off"
    path.write_text("update:\n  autonomy: on\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_imessage_mode_defaults_to_todays_self_dm_posture(tmp_path: Path) -> None:
    """Existing installs must be untouched by the dedicated-account work."""
    assert load_config(tmp_path / "none.yaml").imessage_mode == "self"
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  mode: dedicated\n")
    assert load_config(path).imessage_mode == "dedicated"


def test_a_typo_in_imessage_mode_is_refused_not_coerced(tmp_path: Path) -> None:
    """Reading a typo as `self` would leave the echo machinery on for a chief
    that has its own Apple ID — 🤖-stamped replies and a scope for a chat that
    isn't its own."""
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  mode: dedicted\n")
    with pytest.raises(ConfigError, match="imessage.mode"):
        load_config(path)


def test_reaching_the_owners_store_without_self_handles_is_refused(
    tmp_path: Path,
) -> None:
    """`self_handles` is the only thing stopping the echo loop once chief also
    polls the owner's store: chief's replies land there as ordinary inbound
    rows and dedicated mode has already turned BOT_PREFIX off. "Set both or
    neither" is documented — fail closed on it like `imessage.mode` does."""
    path = tmp_path / "config.yaml"
    both = "imessage:\n  mode: dedicated\n  owner_db_path: /o/chat.db\n"
    path.write_text(both)
    with pytest.raises(ConfigError, match="self_handles"):
        load_config(path)
    path.write_text(both + "  self_handles: ['chief@example.com']\n")
    assert load_config(path).imessage_self_handles == ("chief@example.com",)
    # Neither is fine, and `self` mode never reaches the owner's store at all.
    path.write_text("imessage:\n  mode: dedicated\n")
    assert load_config(path).imessage_owner_db_path is None
    path.write_text("imessage:\n  mode: self\n  owner_db_path: /o/chat.db\n")
    assert load_config(path).imessage_owner_db_path == Path("/o/chat.db")


def test_a_typo_in_update_autonomy_is_refused_not_coerced(tmp_path: Path) -> None:
    """Neither "silently off" nor "silently on" is an acceptable reading of a
    typo in the key that governs unattended conflict resolution."""
    path = tmp_path / "config.yaml"
    path.write_text("update:\n  autonomy: yes-please\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_subagent_and_peer_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert config.subagents_max_concurrent == 6
    assert config.subagents_idle_timeout_s == 1800
    assert config.peers_loop_warn_count == 8
    assert config.peers_loop_window_s == 600


def test_subagent_and_peer_yaml_override(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "subagents:\n  max_concurrent: 2\n  idle_timeout_s: 60\n"
        "peers:\n  loop_warn_count: 3\n  loop_window_s: 30\n"
    )
    config = load_config(path)
    assert config.subagents_max_concurrent == 2
    assert config.subagents_idle_timeout_s == 60
    assert config.peers_loop_warn_count == 3
    assert config.peers_loop_window_s == 30


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ("subagents:\n  max_concurrent: 0\n", "max_concurrent: .*greater than 0"),
        ("subagents:\n  idle_timeout_s: -5\n", "idle_timeout_s: .*greater than 0"),
        ("peers:\n  loop_warn_count: lots\n", "loop_warn_count: .*valid integer"),
        ("peers:\n  loop_window_s: 1.5\n", "loop_window_s: .*valid integer"),
        ("peers:\n  loop_window_s: true\n", "loop_window_s: .*valid integer"),
    ],
)
def test_subagent_and_peer_values_must_be_positive_ints(
    tmp_path: Path, block: str, message: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(block)
    with pytest.raises(ConfigError, match=message):
        load_config(path)


def test_squad_defaults_and_yaml_override(tmp_path: Path) -> None:
    default = load_config(tmp_path / "missing.yaml")
    assert (
        default.squads_max_members,
        default.squads_max_concurrent,
        default.squads_max_subagents,
    ) == (6, 6, 6)
    path = tmp_path / "config.yaml"
    path.write_text(
        "squads:\n  max_members: 2\n  max_concurrent: 3\n  max_subagents: 4\n"
    )
    config = load_config(path)
    assert (
        config.squads_max_members,
        config.squads_max_concurrent,
        config.squads_max_subagents,
    ) == (2, 3, 4)


@pytest.mark.parametrize("key", ["max_members", "max_concurrent", "max_subagents"])
def test_squad_limits_must_be_positive(tmp_path: Path, key: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"squads:\n  {key}: 0\n")
    with pytest.raises(ConfigError, match=f"{key}: .*greater than 0"):
        load_config(path)


def test_mode_flip_stays_inside_the_imessage_block(tmp_path: Path) -> None:
    """With no `mode:` under `imessage:`, a later block's `mode:` is untouched."""
    config = tmp_path / "config.yaml"
    text = "imessage:\n  enabled: true\nupdate:\n  mode: clean-only\n"
    config.write_text(text)
    assert not set_dedicated_mode(config)
    assert config.read_text() == text


def test_every_default_is_written_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load path holds no defaults of its own: an empty config is `Config()`."""
    monkeypatch.chdir(tmp_path)  # no secrets/ here
    for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "CHIEF_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert load_config(tmp_path / "missing.yaml") == Config()


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("web_port: [1]\n", "web_port"),
        ("gate: 5\n", "gate"),
        ("gate:\n  never: shell\n", "gate.never"),
        ("shell:\n  timeout_seconds: fast\n", "shell.timeout_seconds"),
        ("compaction:\n  windows:\n    opus: big\n", "compaction.windows.opus"),
        ("models:\n  temperature: warm\n", "models.temperature"),
        ("provider_backends: [a]\n", "provider_backends"),
        ("provider_aliases:\n  opus: {backend: proxy}\n", "provider_aliases.opus"),
        ("stream:\n  channel_defaults: rich\n", "stream.channel_defaults"),
    ],
)
def test_a_wrong_shaped_value_names_its_yaml_key(
    tmp_path: Path, text: str, key: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=rf"^{re.escape(key)}\b"):
        load_config(path)


def test_an_empty_value_reads_as_unset(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port:\ngate:\nimessage:\n  db_path: ''\n")
    assert load_config(path) == load_config(tmp_path / "missing.yaml")


def test_a_bad_mcp_server_block_is_named_without_echoing_its_contents(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("mcp_servers:\n  hound: 'Bearer sk-secret'\n")
    with pytest.raises(ConfigError, match="mcp_servers.hound") as caught:
        load_config(path)
    # The whole traceback, not just the message: a chained error is logged too.
    assert "sk-secret" not in "".join(traceback.format_exception(caught.value))


def test_a_scalar_backend_is_refused_without_echoing_it(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("provider_backends:\n  p: 'sk-inline-key'\n")
    with pytest.raises(ConfigError, match="provider_backends") as caught:
        load_config(path)
    assert "sk-inline-key" not in "".join(traceback.format_exception(caught.value))


def test_an_empty_env_var_does_not_hide_the_yaml_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 9000\n")
    monkeypatch.setenv("CHIEF_WEB_PORT", "")
    assert load_config(path).web_port == 9000


def test_a_blank_model_role_reads_as_unset(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: x\n  downgrade:\n")
    assert load_config(path).models == {"default": "x"}


def test_an_unreadable_secret_loads_as_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The macOS shell sandbox lets a secret be seen but not read: a chief
    # command run from that shell (config_apply) must still load its config.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    secret = tmp_path / "secrets" / "openrouter_api_key"
    secret.parent.mkdir()
    secret.write_text("sk-x")
    secret.chmod(0)
    try:
        if os.access(secret, os.R_OK):
            pytest.skip("running as root; permissions are not enforced")
        assert load_config(tmp_path / "config.yaml").openrouter_api_key == ""
    finally:
        secret.chmod(0o600)


def test_code_owned_paths_default_to_the_code_dir() -> None:
    config = load_config(TEMPLATE)
    assert config.packages_dir == code_dir() / "packages"
    assert config.packages_dir.is_dir()
    assert config.compaction_prompt_file.is_file()
    assert config.compaction_prompt_file.is_absolute()


def test_update_source_defaults_to_the_official_repo(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("update:\n  source:\n")
    assert load_config(path).update_source == DEFAULT_UPDATE_SOURCE


@pytest.mark.parametrize(
    "source",
    [
        "https://example.com/chief.git",
        "ssh://git@example.com/chief.git",
        "git@example.com:o/chief.git",
        "file:///srv/chief.git",
        "/srv/chief",
    ],
)
def test_update_source_accepts_repo_urls_and_local_paths(
    tmp_path: Path, source: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"update:\n  source: '  {source} '\n")
    assert load_config(path).update_source == source


@pytest.mark.parametrize(
    "source", ["'ext::sh -c x'", "--upload-pack=x", "http://example.com/c.git", "7"]
)
def test_update_source_refuses_ext_and_option_shaped_values(
    tmp_path: Path, source: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"update:\n  source: {source}\n")
    with pytest.raises(ConfigError, match="update.source"):
        load_config(path)


def test_tool_profiles_load(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "tool_profiles:\n"
        "  reviewer: {allow: [read_file, 'mcp_docs_*'], deny: [shell]}\n"
        "  quiet: {deny: [shell]}\n"
    )
    assert load_config(path).tool_profiles == {
        "reviewer": ToolProfile(allow=("read_file", "mcp_docs_*"), deny=("shell",)),
        "quiet": ToolProfile(deny=("shell",)),
    }


def test_tool_profiles_default_to_none(tmp_path: Path) -> None:
    assert load_config(tmp_path / "missing.yaml").tool_profiles == {}


@pytest.mark.parametrize(
    ("profiles", "match"),
    [
        ("{p: {allow: [shell], deny: [shell]}}", "both allow and deny"),
        ("{readonly: {allow: [read_file]}}", "built in"),
        ("{p: {allow: shell}}", "list"),
        ("{p: {allow: [1]}}", "list"),
        ("{p: {allow: ['']}}", "list"),
        ("{p: [shell]}", "mapping"),
        ("{p: {other: [x]}}", "unknown key"),
        ("{p: {deny: [send_msg]}}", "send_msg"),
        ("{p: {deny: ['send_*']}}", "send_msg"),
        ("[p]", "mapping"),
    ],
)
def test_a_bad_tool_profile_is_refused(
    tmp_path: Path, profiles: str, match: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"tool_profiles: {profiles}\n")
    with pytest.raises(ConfigError, match=match):
        load_config(path)
