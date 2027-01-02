"""Config loading: defaults, yaml, env overrides, secret file fallback, and the
deterministic config-writer (``merge_config`` / ``config_apply``)."""

import dataclasses
import os
import re
import traceback
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief.config import (
    AliasSpec,
    AlwaysScope,
    BackendSpec,
    ClassifierSettings,
    Config,
    ConfigError,
    ToolProfile,
    edit_classifiers,
    edit_tool_profiles,
    load_config,
    load_raw,
    merge_config,
)
from chief.config.write import turn_off
from chief.config_apply import main as config_apply_main
from chief.home import code_dir
from chief.policy import StreamPolicy

TEMPLATE = Path(__file__).parents[2] / "config.default.yaml"


#: One non-default value per yaml key, and the field it must land in. Written out
#: rather than derived: this is the config file's public contract.
EVERY_KEY = """
db_path: x.db
socket_path: x.sock
max_concurrent_sessions: 2
provider_base_url: http://127.0.0.1:8000/v1
web_host: 0.0.0.0
web_port: 9
skills_dir: sk
agents_dir: ag
classifiers_dir: cl
packages_dir: .
packages_repo: file:///pkgs
quiet_hours: 22-7
mcp_servers: {hound: {url: http://h}}
models:
  {default: test/model, default_classifier: test/cheap, temperature: 0.7,
   default_effort: high}
classifiers:
  wake-judge: {model: jev, threshold: 0.4, thresholds: {leak: 0.2}}
provider_backends: {proxy: {base_url: http://b}}
provider_aliases: {opus: {backend: proxy, model: m, effort: xhigh}}
tool_profiles:
  reviewer: {allow: [read_file, 'mcp_docs_*'], deny: [shell]}
  quiet: {deny: [shell]}
gate:
  never: [a]
  approved: [b]
  always_ask: [vault_rotate]
  always_scope: {t: [item, command], p: {hook: playwright}}
  announce: false
budget: {cap_usd: 5, warn_ratio: 0.5}
shell:
  timeout_seconds: 45
  output_limit: 7
  sandbox: false
  blocked_paths: [~/x]
  unblocked_paths: [~/.aws]
  network_commands: [rsync]
  network_errors: [boom]
hooks: {timeout_seconds: 3, disabled: [foo]}
imessage:
  enabled: true
  owner_handles: ['+1']
  self_handles: [chief@example.com]
  db_path: chat.db
  owner_db_path: /o/chat.db
  poll_seconds: 5
compaction:
  ratio: 0.8
  limit: 250000
  keep_chat: 4
  keep_recent: 8
  trim_tool_tokens: 200
  prompt_file: .
  note_max_tokens: 3000
  idle_default_s: 600
  idle_global_s: 7200
  default_window: 100000
  windows: {opus: 200000}
  message_budget: 11
stream: {channel_defaults: {cli: {deltas: true}}}
subagents: {max_concurrent: 3, idle_timeout_s: 60, restart_wait_s: 30}
squads: {max_members: 2, max_concurrent: 3, max_subagents: 4,
  quiet_minutes: 7, outside_wakes_per_hour: 4}
peers: {loop_warn_count: 5, loop_window_s: 30}
update: {autonomy: full, schedule: 0 9 * * *, source: /srv/chief}
typesafe:
  base_url: http://ts
  model: jev-2
  screen_threshold: 0.7
  usd_per_mtok: 1.5
  timeout_s: 4
  screen_tools: ['mcp_google-workspace_*']
"""
EVERY_FIELD = {
    "db_path": Path("x.db"),
    "socket_path": Path("x.sock"),
    "max_concurrent_sessions": 2,
    "provider_base_url": "http://127.0.0.1:8000/v1",
    "web_host": "0.0.0.0",
    "web_port": 9,
    "skills_dir": Path("sk"),
    "agents_dir": Path("ag"),
    "classifiers_dir": Path("cl"),
    "packages_dir": Path("."),
    "packages_repo": "file:///pkgs",
    "quiet_hours": "22-7",
    "mcp_servers": {"hound": {"url": "http://h"}},
    # ``temperature`` and ``default_effort`` sit in the block but are no roles.
    "models": {"default": "test/model", "default_classifier": "test/cheap"},
    "temperature": 0.7,
    "default_effort": "high",
    "classifiers": {
        "wake-judge": ClassifierSettings(
            model="jev", threshold=0.4, thresholds={"leak": 0.2}
        )
    },
    "provider_backends": {"proxy": BackendSpec(base_url="http://b", api_key="")},
    "provider_aliases": {"opus": AliasSpec("proxy", "m", effort="xhigh")},
    "tool_profiles": {
        "reviewer": ToolProfile(allow=("read_file", "mcp_docs_*"), deny=("shell",)),
        "quiet": ToolProfile(deny=("shell",)),
    },
    "gate_never": ("a",),
    "gate_approved": ("b",),
    "gate_always_ask": ("vault_rotate",),
    "gate_always_scope": {
        "t": AlwaysScope(args=("item", "command")),
        "p": AlwaysScope(hook="playwright"),
    },
    "gate_announce": False,
    "budget_cap_usd": 5.0,
    "budget_warn_ratio": 0.5,
    "shell_timeout_seconds": 45.0,
    "shell_output_limit": 7,
    "shell_sandbox": False,
    "shell_blocked_paths": ("~/x",),
    "shell_unblocked_paths": ("~/.aws",),
    "shell_network_commands": ("rsync",),
    "shell_network_errors": ("boom",),
    "hooks_timeout_seconds": 3.0,
    "hooks_disabled": ("foo",),
    "imessage_enabled": True,
    "imessage_owner_handles": ("+1",),
    "imessage_self_handles": ("chief@example.com",),
    "imessage_db_path": Path("chat.db"),
    "imessage_owner_db_path": Path("/o/chat.db"),
    "imessage_poll_seconds": 5.0,
    "compaction_ratio": 0.8,
    "compaction_limit": 250000,
    "compaction_keep_chat": 4,
    "compaction_keep_recent": 8,
    "compaction_trim_tool_tokens": 200,
    "compaction_prompt_file": Path("."),
    "compaction_note_max_tokens": 3000,
    "compaction_idle_default_s": 600,
    "compaction_idle_global_s": 7200,
    "compaction_default_window": 100_000,
    "compaction_windows": {"opus": 200_000},
    "compaction_message_budget": 11,
    "stream_channel_defaults": {"cli": StreamPolicy(deltas=True)},
    "subagents_max_concurrent": 3,
    "subagents_idle_timeout_s": 60,
    "subagents_restart_wait_s": 30,
    "squads_max_members": 2,
    "squads_max_concurrent": 3,
    "squads_max_subagents": 4,
    "squads_quiet_minutes": 7,
    "squads_outside_wakes_per_hour": 4,
    "peers_loop_warn_count": 5,
    "peers_loop_window_s": 30,
    "update_autonomy": "full",
    "update_schedule": "0 9 * * *",
    "update_source": "/srv/chief",
    "typesafe_base_url": "http://ts",
    "typesafe_model": "jev-2",
    "typesafe_screen_threshold": 0.7,
    "typesafe_usd_per_mtok": 1.5,
    "typesafe_timeout_s": 4.0,
    "typesafe_screen_tools": ("mcp_google-workspace_*",),
}
#: Read from the environment or ``secrets/``, never from the yaml.
SECRETS = {"openrouter_api_key", "typesafe_api_key", "web_password"}
#: Read leniently; test_profiles.py covers them.
PROFILES = {"model_profiles", "default_profile", "profile_notices"}


def test_every_yaml_key_reaches_its_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("DB_PATH", "SOCKET_PATH", "PACKAGES_DIR"):
        monkeypatch.delenv(f"CHIEF_{name}", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(EVERY_KEY)
    config = load_config(path)
    assert {name: getattr(config, name) for name in EVERY_FIELD} == EVERY_FIELD
    # A new key has to be added above, with a value that is not its default.
    names = {field.name for field in dataclasses.fields(Config)}
    assert names == EVERY_FIELD.keys() | SECRETS | PROFILES
    default = Config()
    assert [n for n, v in EVERY_FIELD.items() if getattr(default, n) == v] == []


def test_a_secret_in_the_yaml_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # config.yaml is committed to the instance's history; a key there must not work.
    monkeypatch.chdir(tmp_path)
    for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "CHIEF_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("".join(f"{name}: leaked\n" for name in sorted(SECRETS)))
    config = load_config(path)
    assert {getattr(config, name) for name in SECRETS} == {""}


@pytest.mark.parametrize(
    "name",
    [
        "db_path",
        "socket_path",
        "max_concurrent_sessions",
        "provider_base_url",
        "web_host",
        "web_port",
        "skills_dir",
        "agents_dir",
        "classifiers_dir",
        "packages_dir",
        "packages_repo",
    ],
)
def test_each_env_override_beats_the_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"{name}: 1\n" if name.startswith(("max", "web_p")) else "")
    value = {"packages_repo": "/77", "provider_base_url": "http://h/77"}.get(name, "77")
    monkeypatch.setenv(f"CHIEF_{name.upper()}", value)
    assert str(getattr(load_config(path), name)) == value


def test_typesafe_key_resolves_secret_then_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "typesafe_api_key").write_text("ts-secret\n")
    config = load_config(tmp_path / "missing.yaml")
    assert config.typesafe_api_key == "ts-secret"
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-env")
    assert load_config(tmp_path / "missing.yaml").typesafe_api_key == "ts-env"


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
    assert (backend.kind, backend.base_url) == ("openai", "http://127.0.0.1:8000/v1")
    # Env var unset -> falls back to the secret file.
    assert backend.api_key == "from-secret"
    assert backend.key_source == "secrets/proxy_api_key"
    assert config.provider_aliases["opus"] == AliasSpec(
        backend="proxy", model="claude-opus-4-8"
    )

    # Env var, when set, wins over the secret file.
    monkeypatch.setenv("PROXY_KEY", "from-env")
    reloaded = load_config(tmp_path / "config.yaml")
    assert reloaded.provider_backends["proxy"].api_key == "from-env"
    assert reloaded.provider_backends["proxy"].key_source == "env var PROXY_KEY"


@pytest.mark.parametrize(
    "key",
    [
        "api_key_secret: web_password",
        "api_key_secret: WEB_PASSWORD",
        "api_key_secret: web_session_secret",
        "api_key_secret: ./web_password",
        "api_key_secret: models/../web_session_secret",
        "api_key_secret: {home}/secrets/web_password",
        "api_key_secret: linked",
        "api_key_env: CHIEF_WEB_PASSWORD",
    ],
)
def test_a_backend_key_is_only_a_model_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "linked").symlink_to("web_password")
    field, value = key.format(home=tmp_path).split(": ")
    path = tmp_path / "config.yaml"
    path.write_text(
        f"provider_backends:\n  p:\n    base_url: http://b\n    {field}: {value}\n"
    )
    with pytest.raises(ConfigError, match="not a model key") as refused:
        load_config(path)
    said = str(refused.value)
    assert said.startswith(f"provider_backends.p.{field}: ") and "write" in said
    assert value not in said


@pytest.mark.parametrize("name", ["models/p", "./p", "{home}/elsewhere/p"])
def test_a_backend_key_file_may_be_named_by_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.chdir(tmp_path)
    name = name.format(home=tmp_path)
    file = tmp_path / "secrets" / name
    (tmp_path / "secrets").mkdir()
    file.parent.mkdir(exist_ok=True)
    file.write_text("sk-path")
    path = tmp_path / "config.yaml"
    path.write_text(
        "provider_backends:\n  p:\n    base_url: http://b\n"
        f"    api_key_secret: {name}\n"
    )
    backend = load_config(path).provider_backends["p"]
    assert backend.api_key == "sk-path"
    assert backend.key_source == str(Path("secrets") / name)


@pytest.mark.parametrize(
    "url", ["bare-host", "ftp://b", "https://", "http://[b", "//b/v1"]
)
@pytest.mark.parametrize("key", ["provider_base_url", "provider_backends.p.base_url"])
def test_a_provider_address_needs_http_and_a_host(
    tmp_path: Path, url: str, key: str
) -> None:
    path = tmp_path / "config.yaml"
    block = f"'{url}'"
    path.write_text(
        f"provider_base_url: {block}\n"
        if key == "provider_base_url"
        else f"provider_backends:\n  p:\n    base_url: {block}\n"
    )
    with pytest.raises(ConfigError, match=key) as caught:
        load_config(path)
    assert url not in str(caught.value).replace("http(s)", "")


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


@pytest.mark.parametrize(
    ("written", "effort"),
    [("xhigh", "xhigh"), ("off", "off"), ("'OFF'", "off"), ("", None), ("''", None)],
)
def test_the_default_effort_is_a_level_off_or_unset(
    tmp_path: Path, written: str, effort: str | None
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"models:\n  default_effort: {written}\n")
    config = load_config(path)
    assert config.default_effort == effort
    assert "default_effort" not in config.models


def test_a_default_effort_that_names_no_level_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default_effort: on\n")
    with pytest.raises(ConfigError, match="models.default_effort"):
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


@pytest.mark.parametrize(
    ("written", "handles"),
    [("'+1'", ("+1",)), ("['+1', '+2']", ("+1", "+2")), ("''", ()), ("", ())],
)
def test_owner_handles_take_one_string_a_list_or_nothing(
    tmp_path: Path, written: str, handles: tuple[str, ...]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"imessage:\n  owner_handles: {written}\n")
    assert load_config(path).imessage_owner_handles == handles


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("imessage:\n  owner_handles: [+15551234567]\n", "imessage.owner_handles"),
        ("imessage:\n  owner_handles: +15551234567\n", "imessage.owner_handles"),
        ("imessage:\n  owner_handles: ['+1', 15551234567]\n", "imessage.owner_handles"),
        ("budget:\n  cap_usd: .nan\n", "budget.cap_usd"),
        ("budget:\n  cap_usd: -5\n", "budget.cap_usd"),
        ("max_concurrent_sessions: 0\n", "max_concurrent_sessions"),
        ("max_concurrent_sessions: -1\n", "max_concurrent_sessions"),
    ],
)
def test_a_value_that_would_misfire_is_refused_naming_key_value_and_fix(
    tmp_path: Path, text: str, key: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=rf"^{re.escape(key)}: .+ — "):
        load_config(path)


def test_a_config_that_is_not_a_mapping_is_refused_with_its_type(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- a\n")
    with pytest.raises(ConfigError, match="must be a mapping, got list"):
        load_config(path)


def test_a_bare_off_results_mode_reads_as_off(tmp_path: Path) -> None:
    # The docs promise `results: off`; YAML 1.1 reads the bare word as False.
    path = tmp_path / "config.yaml"
    path.write_text("stream:\n  channel_defaults:\n    cli:\n      results: off\n")
    assert load_config(path).stream_channel_defaults["cli"].results == "off"


def test_a_quoted_off_switch_reads_as_off(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("stream:\n  channel_defaults:\n    cli:\n      deltas: 'off'\n")
    assert load_config(path).stream_channel_defaults["cli"].deltas is False


def test_zero_idle_seconds_means_off_not_invalid(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("compaction: {idle_global_s: 0, idle_default_s: 0}\n")
    config = load_config(path)
    assert (config.compaction_idle_global_s, config.compaction_idle_default_s) == (0, 0)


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
    # owner_db_path is refused without self_handles: written one at a time, the
    # first would fail validation.
    monkeypatch.chdir(tmp_path)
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


@pytest.mark.parametrize(
    "text",
    [
        "block:\n  a: 1\nblock:\n  a: 1\n",
        "models:\n  default: a\n  block: b\n  block: c\n",
        "mcp_servers: {h: [{block: 1, block: 2}]}\n",
    ],
)
def test_load_raw_rejects_duplicate_keys(tmp_path: Path, text: str) -> None:
    # PyYAML's silent last-wins let a triple-appended config block pass every
    # check in prod (audit H5) — the strict loader fails the second copy.
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError, match="duplicate key 'block'"):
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


@pytest.mark.parametrize(
    "value",
    # Bare, the loader's YAML 1.1 reads these as a bool, number, date or null...
    ["off", "Yes", "true", "9:30", "1:2:3", "010", "0x1F", "1e3", "1_000", ".nan"]
    + ["2026-01-01", "null", "~", "", "<<", "=", "+15551234567"]
    # ...and these as YAML of their own.
    + ["#x", "a #b", "a: b", "a:", "- x", "[a", "{a", "*a", "&a", "!t", "%d", "@x"]
    + ["|", ">", "'", '"', "? a", "---", "...", " lead", "trail ", "\\n", "a\nb", "\n"]
    + ["a\r\nb", "tab\tx", "\x07", "\u2028", "\ufeff", "é🎉", "x" * 300 + " y"],
)
def test_merge_config_writes_any_string_back_as_itself(
    tmp_path: Path, value: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("# top\nweb_port: 8130  # kept\n")
    pkg = {"mode": value, "list": [value, {"nested": value}], "n": 3}
    merge_config({"pkg": pkg}, path)
    assert load_raw(path) == {"web_port": 8130, "pkg": pkg}
    assert path.read_text().startswith("# top\nweb_port: 8130  # kept\n")


@pytest.mark.parametrize("key", ["off", "no", "null", "9:30", "1.5", "yes"])
def test_merge_config_writes_any_key_back_as_itself(tmp_path: Path, key: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port: 8130\n")
    merge_config({"pkg": {key: 1}}, path)
    assert load_raw(path) == {"web_port": 8130, "pkg": {key: 1}}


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


@pytest.mark.parametrize(
    ("written", "level"),
    # YAML 1.1 turns a bare `off` into False, which is what was meant.
    [("off", "off"), ("'off'", "off"), ("clean-only", "clean-only"), ("full", "full")],
)
def test_update_autonomy_levels(tmp_path: Path, written: str, level: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"update:\n  autonomy: {written}\n")
    assert load_config(path).update_autonomy == level


def test_a_leftover_dedicated_mode_line_is_ignored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  mode: dedicated\n")
    config = load_config(path)
    assert caplog.records == []
    assert config == load_config(tmp_path / "none.yaml")


def test_self_mode_is_refused_with_what_to_do(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("imessage:\n  mode: self\n")
    with pytest.raises(ConfigError, match="own Apple ID.*delete.*OPERATIONS.md"):
        load_config(path)


def test_reaching_the_owners_store_without_self_handles_is_refused(
    tmp_path: Path,
) -> None:
    """`self_handles` is the only thing stopping the echo loop once chief also
    polls the owner's store: chief's replies land there as ordinary inbound
    rows. "Set both or neither" is documented — fail closed on it."""
    path = tmp_path / "config.yaml"
    reach = "imessage:\n  owner_db_path: /o/chat.db\n"
    path.write_text(reach)
    with pytest.raises(ConfigError, match="self_handles"):
        load_config(path)
    path.write_text(reach + "  self_handles: ['chief@example.com']\n")
    assert load_config(path).imessage_self_handles == ("chief@example.com",)


def test_squad_limits_default_to_six(tmp_path: Path) -> None:
    config = load_config(tmp_path / "missing.yaml")
    assert (
        config.squads_max_members,
        config.squads_max_concurrent,
        config.squads_max_subagents,
    ) == (6, 6, 6)


def test_every_default_is_written_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load path holds no defaults of its own: an empty config is `Config()`."""
    monkeypatch.chdir(tmp_path)  # no secrets/ here
    for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "CHIEF_WEB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert load_config(tmp_path / "missing.yaml") == Config()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("web_port", "[1]"),
        ("gate", "5"),
        ("gate.never", "shell"),
        ("gate.always_scope.t", "[]"),
        ("gate.always_scope.t", "{hook: ''}"),
        ("gate.always_scope.t", "{other: x}"),
        ("gate.always_scope.t", "{hook: a, other: x}"),
        ("gate.always_scope.t", "[1]"),
        ("gate.always_scope.t", "item"),
        ("gate.always_scope.t", "3"),
        ("shell.timeout_seconds", "fast"),
        ("models.temperature", "warm"),
        ("classifiers", "[a]"),
        ("classifiers.x", "haiku"),
        ("classifiers.x", "{modle: haiku}"),
        ("classifiers.x.model", "5"),
        ("provider_backends", "[a]"),
        ("provider_backends.x.kind", "gemini"),
        ("provider_backends.x", "{}"),
        ("provider_aliases.opus", "{backend: proxy}"),
        # YAML reads a bare on as True, which names no level.
        ("provider_aliases.opus.effort", "on"),
        ("update.autonomy", "on"),
        ("update.autonomy", "yes-please"),
        ("update.source", "'ext::sh -c x'"),
        ("update.source", "--upload-pack=x"),
        ("update.source", "http://example.com/c.git"),
        ("update.source", "7"),
        ("packages_repo", "'ext::sh -c x'"),
        ("packages_repo", "--upload-pack=x"),
        ("packages_repo", "7"),
        # A bare +1555... parses as an int without its "+": the chat scope would
        # silently match nobody (this once put a box in a boot loop).
        ("imessage.owner_handles", "+15551234567"),
        ("imessage.owner_handles", "{a: 1}"),
        ("imessage.mode", "self"),
        ("imessage.mode", "dedicted"),
        ("stream.channel_defaults", "rich"),
        ("stream.channel_defaults", "{cli: {bogus: true}}"),
        ("typesafe.screen_threshold", "0"),
        ("typesafe.screen_threshold", "1.01"),
        ("compaction.ratio", "0"),
        ("compaction.ratio", "1.5"),
        ("compaction.ratio", ".nan"),
        ("compaction.limit", "-1"),
        ("compaction.limit", "1.5"),
        ("compaction.limit", "true"),
        ("compaction.windows.opus", "big"),
        ("compaction.keep_chat", "0"),
        ("compaction.keep_recent", "-1"),
        ("compaction.trim_tool_tokens", "0"),
        ("compaction.note_max_tokens", "0"),
        ("compaction.idle_global_s", "-1"),
        ("compaction.idle_default_s", "-1"),
        ("squads.max_members", "0"),
        ("squads.max_concurrent", "0"),
        ("squads.max_subagents", "0"),
        ("subagents.max_concurrent", "0"),
        ("subagents.idle_timeout_s", "-5"),
        ("subagents.restart_wait_s", "-5"),
        ("peers.loop_warn_count", "lots"),
        ("peers.loop_window_s", "1.5"),
        ("peers.loop_window_s", "true"),
    ],
)
def test_a_bad_value_is_refused_by_its_yaml_key(
    tmp_path: Path, key: str, value: str
) -> None:
    path = tmp_path / "config.yaml"
    *blocks, last = key.split(".")
    opened = "".join(f"{'  ' * n}{block}:\n" for n, block in enumerate(blocks))
    path.write_text(f"{opened}{'  ' * len(blocks)}{last}: {value}\n")
    with pytest.raises(ConfigError, match=rf"^{re.escape(key)}\b"):
        load_config(path)


@pytest.mark.parametrize("value", [0, 1, 0.4, 1.0])
def test_a_compaction_limit_is_tokens_or_a_share(
    tmp_path: Path, value: int | float
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"compaction:\n  limit: {value}\n")
    loaded = load_config(path).compaction_limit
    assert (loaded, type(loaded)) == (value, type(value))


def test_an_empty_value_reads_as_unset(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("web_port:\ngate:\nupdate:\n  source:\nimessage:\n  db_path: ''\n")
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


@pytest.mark.parametrize(
    "block", ["", " {x: }", " {x: {model: }}", " {x: {model: ''}}"]
)
def test_a_blank_classifier_model_reads_as_unset(tmp_path: Path, block: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"classifiers:{block}\n")
    assert load_config(path).classifiers == {}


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
def test_both_git_sources_accept_repo_urls_and_local_paths(
    tmp_path: Path, source: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"update:\n  source: '  {source} '\npackages_repo: ' {source}'\n")
    config = load_config(path)
    assert (config.update_source, config.packages_repo) == (source, source)


def test_an_empty_packages_repo_fetches_none_and_a_blank_one_is_the_default(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("packages_repo: ''\n")
    assert load_config(path).packages_repo == ""
    path.write_text("packages_repo:\n")
    assert load_config(path).packages_repo == Config().packages_repo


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
        ("{texting: {deny: [shell]}}", "needs an allow"),
        ("{full: {deny: [shell]}}", "needs an allow"),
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


@pytest.mark.parametrize("color", ["purple", "[1]", "nonsense", "null"])
def test_a_tool_profiles_color_is_never_a_reason_to_refuse_it(
    tmp_path: Path, color: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"tool_profiles: {{p: {{allow: [shell], color: {color}}}}}\n"
        "tool_list_order: {not: a list}\n"
    )

    assert load_config(path).tool_profiles == {"p": ToolProfile(allow=("shell",))}


BLOCK_PROFILES = """\
# top
tool_profiles:
  # about a
  a:
    allow: [x, y]  # why
  # about b
  b:
    allow:
      - x  # keep x
      - y

# about peers
peers:
  loop_warn_count: 8
"""
FLOW_PROFILES = """\
tool_profiles: {a: {allow: [x, y]}, b: {allow: [x, y]}}

# about peers
peers:
  loop_warn_count: 8
"""


@pytest.mark.parametrize("text", [BLOCK_PROFILES, FLOW_PROFILES])
def test_edit_tool_profiles_sets_changes_and_removes_entries(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)

    edit_tool_profiles(
        {
            "a": {"allow": ["y", "z"], "deny": ["q"], "color": "teal"},
            "b": None,
            "off": {"allow": ["on"]},
        },
        ["full", "off", "a"],
        path,
    )

    raw = load_raw(path)
    assert raw["tool_profiles"] == {
        "a": {"allow": ["y", "z"], "deny": ["q"], "color": "teal"},
        "off": {"allow": ["on"]},
    }
    assert raw["tool_list_order"] == ["full", "off", "a"]
    assert raw["peers"] == {"loop_warn_count": 8}
    assert "# about peers\npeers:" in path.read_text()


@pytest.mark.parametrize(
    "entries",
    [
        {"b": None},
        {"a": None, "b": None},
        {"b": {"allow": ["x"]}},
        {"b": {"allow": ["z"]}},
        {"b": {"allow": [], "deny": ["z"]}},
        {"b": {"allow": ["x", "y"], "color": "teal"}},
        {"c": {"allow": ["x"]}},
    ],
)
def test_edit_tool_profiles_keeps_the_comment_above_the_next_key(
    tmp_path: Path, entries: dict[str, dict[str, object] | None]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(BLOCK_PROFILES)

    edit_tool_profiles(entries, path=path)

    text = path.read_text()
    assert "\n# about peers\npeers:" in text
    if "a" not in entries:
        assert "# about a" in text and "# why" in text


def test_edit_tool_profiles_clears_a_key_given_as_none(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("tool_profiles:\n  1: {allow: [x], deny: [y], color: teal}\n")

    edit_tool_profiles({"1": {"allow": ["x"], "deny": [], "color": None}}, path=path)

    assert load_raw(path)["tool_profiles"] == {1: {"allow": ["x"]}}


def test_edit_tool_profiles_that_would_not_load_leaves_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(BLOCK_PROFILES)

    with pytest.raises(ConfigError, match=r"tool_profiles\.a"):
        edit_tool_profiles({"a": {"allow": ["x"], "deny": ["x"]}}, path=path)

    assert path.read_text() == BLOCK_PROFILES


@pytest.mark.parametrize("old", ["\n  - a\n  - b\n", " {not: a list}\n", " [a]\n"])
def test_a_new_order_keeps_the_comment_below_the_old_one(
    tmp_path: Path, old: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"tool_list_order:{old}\n# about\nweb_port: 9\n")

    edit_tool_profiles({}, ["b", "a"], path)

    assert load_raw(path) == {"tool_list_order": ["b", "a"], "web_port": 9}
    assert "\n# about\nweb_port" in path.read_text()


def test_a_file_that_does_not_parse_is_named_and_left(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("a: [\n")

    with pytest.raises(ConfigError, match="not valid YAML"):
        edit_tool_profiles({"a": {"allow": ["x"]}}, path=path)

    assert path.read_text() == "a: [\n"


ENDING = "\n# later:\n#   web_port: 9\n\n# the end"


@pytest.mark.parametrize("newline", ["", "\n"])
@pytest.mark.parametrize(
    "last",
    [
        "tool_profiles:\n  a: {allow: [x]}\n  b:\n    allow:\n      - x\n      - y\n",
        "tool_profiles:\n  a: {allow: [x]}\n  b: {allow: [x, y]}  # why\n",
        "tool_profiles:\n  b: {allow: [x, y]}\ntool_list_order:\n  - b\n  - a\n",
        "tool_profiles:\n  b: {allow: [x, y]}\ntool_list_order: [b, a]\n",
        "tool_profiles:\n  b: {allow: [x, y]}\nweb_port: 9\n",
    ],
)
@pytest.mark.parametrize(
    "entries",
    [
        {"b": {"allow": ["y", "z"], "color": "teal"}},
        {"b": {"allow": ["x"]}},
        {"new": {"allow": ["x"]}},
        {"b": None},
        {},
    ],
)
def test_edit_tool_profiles_keeps_the_comments_that_end_the_file(
    tmp_path: Path, last: str, newline: str, entries: dict[str, Any]
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(last + ENDING + newline)

    for order in (["a", "b"], ["b", "a"], None):
        if entries != {"b": None} or "b" in load_raw(path).get("tool_profiles", {}):
            edit_tool_profiles(entries, order, path)
        else:
            edit_tool_profiles({}, order, path)

        text = path.read_text()
        assert [line for line in text.splitlines() if line.startswith("#")] == [
            "# later:",
            "#   web_port: 9",
            "# the end",
        ]
        raw = load_raw(path)
        assert raw["tool_list_order"] == (order or ["b", "a"])
        for name, spec in entries.items():
            assert raw.get("tool_profiles", {}).get(name) == spec


@pytest.mark.parametrize(
    "text",
    [
        "tool_profiles:\n  a: {allow: &c [x]}\n  b: {allow: *c}\n",
        "tool_profiles:\n  b: {allow: &c [x]}\n  a: {allow: *c}\n",
        "tool_profiles:\n  a: &a {allow: [x]}\n  b: *a\n",
        "gate: {never: &c [x]}\ntool_profiles:\n  a: {allow: *c}\n",
    ],
)
def test_editing_an_entry_that_shares_its_list_is_refused(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)

    with pytest.raises(ConfigError, match="anchor"):
        edit_tool_profiles({"a": {"allow": ["x", "shell"]}}, path=path)

    assert path.read_text() == text


def test_a_new_entry_can_start_as_a_copy_with_its_comments(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(BLOCK_PROFILES)

    edit_tool_profiles({"c": {"allow": ["y"]}}, path=path, copied="b")

    text = path.read_text()
    assert "  # about b\n  b:\n    allow:\n" in text and "# keep x" in text
    assert "\n# about peers\npeers:" in text
    assert load_raw(path)["tool_profiles"]["c"] == {"allow": ["y"]}


def test_an_entrys_next_key_keeps_the_comment_above_it(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "tool_profiles:\n  a:\n    allow:\n      - x\n      - y\n"
        "    # who\n    permissions: {chats: own}\n"
    )

    edit_tool_profiles({"a": {"allow": ["x", "z"]}}, path=path)

    assert "\n    # who\n    permissions: {chats: own}\n" in path.read_text()
    assert load_raw(path)["tool_profiles"]["a"]["allow"] == ["x", "z"]


@pytest.mark.parametrize(
    ("entries", "copied"),
    [
        ({"True": None}, None),  # what the strict loader calls it
        ({"True": {"allow": ["y"]}}, None),
        ({"yes": {"allow": ["y"]}}, None),  # would change the entry named True
        ({"new": {"allow": ["y"]}}, "True"),
        ({"gone": None}, None),
        ({"new": {"allow": ["y"]}}, "gone"),
    ],
)
def test_an_entry_that_cannot_be_found_by_its_name_is_refused(
    tmp_path: Path, entries: dict[str, Any], copied: str | None
) -> None:
    path = tmp_path / "config.yaml"
    text = "tool_profiles:\n  yes: {allow: [x]}\n  b: {allow: [x]}\n"
    path.write_text(text)

    with pytest.raises(ConfigError, match=r"tool_profiles\.\w+ .*quotes"):
        edit_tool_profiles(entries, path=path, copied=copied)

    assert path.read_text() == text


def test_an_entry_others_share_can_be_removed(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("tool_profiles:\n  a: &a {allow: [x]}\n  b: *a\n")

    edit_tool_profiles({"a": None}, path=path)

    assert load_raw(path)["tool_profiles"] == {"b": {"allow": ["x"]}}


@pytest.mark.parametrize(
    ("block", "chats", "warned"),
    [
        ("{chats: all}", "all", False),
        ("{chats: own}", "own", False),
        ("{chats: everything}", "own", True),
        ("all", "own", True),
        ("{network: true}", None, True),
    ],
)
def test_a_lists_permissions_are_narrow_when_bad(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    block: str,
    chats: str | None,
    warned: bool,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"tool_profiles: {{p: {{allow: [shell], permissions: {block}}}}}\n")
    assert load_config(path).tool_profiles["p"].permissions.chats == chats
    assert ("tool_profiles.p" in caplog.text) is warned


def test_classifier_settings_load_per_classifier(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "classifiers:\n"
        "  leaky: {model: jev, threshold: 0.4, thresholds: {leak: 0.2}}\n"
        "  quiet: {threshold: 1}\n"
    )

    assert load_config(path).classifiers == {
        "leaky": ClassifierSettings(
            model="jev", threshold=0.4, thresholds={"leak": 0.2}
        ),
        "quiet": ClassifierSettings(threshold=1.0),
    }


@pytest.mark.parametrize(
    "block",
    [
        "{a: {threshold: true}}",
        "{a: {threshold: 0}}",
        "{a: {threshold: 1.5}}",
        "{a: {threshold: '0.5'}}",
        "{a: {thresholds: [x]}}",
        "{a: {thresholds: {leak: 0}}}",
        "{a: {thresholds: {leak: false}}}",
        "{a: {thresholds: {leak: null}}}",
        "{a: {thresholds: {leak: 0.5, other: 2}}}",
        "{a: {modle: x}}",
    ],
)
def test_a_bad_classifier_setting_is_refused(tmp_path: Path, block: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"classifiers: {block}\n")

    with pytest.raises(ConfigError, match="classifiers"):
        load_config(path)


CLASSIFIERS_TEXT = """\
# the owner's notes
models:
  default: m/x
  # the judge
  classifier: jev
  classifier_backup: m/y
# about peers
peers: {loop_warn_count: 8}

# the end
"""


def test_edit_classifiers_sets_roles_and_scores_and_keeps_comments(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(CLASSIFIERS_TEXT)

    edit_classifiers(
        {"classifier": "m/z", "classifier_backup": None},
        {"leaky": {"threshold": 0.4, "thresholds": {"leak": 0.2}}},
        path,
    )

    raw = load_raw(path)
    assert raw["models"] == {"default": "m/x", "classifier": "m/z"}
    assert raw["classifiers"] == {
        "leaky": {"threshold": 0.4, "thresholds": {"leak": 0.2}}
    }
    text = path.read_text()
    assert "# the owner's notes" in text and "# about peers\npeers:" in text
    assert text.rstrip().endswith("# the end")


@pytest.mark.parametrize("after", ["web_port: 8131\n", ""])
def test_removing_the_last_model_keeps_the_comments_below_models(
    tmp_path: Path, after: str
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(f"models:\n  classifier: m/x\n# keep me\n{after}")

    edit_classifiers({"classifier": None}, {}, path)

    assert path.read_text().endswith(f"# keep me\n{after}")
    assert "models" not in load_raw(path)


def test_edit_classifiers_removes_what_is_none_or_empty(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "classifiers:\n  a: {threshold: 0.5}\n  b: {model: m, threshold: 0.3}\n"
        "web_port: 9\n"
    )

    edit_classifiers({}, {"a": {"threshold": None}, "b": {"model": ""}}, path)
    assert load_raw(path) == {"classifiers": {"b": {"threshold": 0.3}}, "web_port": 9}

    edit_classifiers({}, {"b": {"threshold": None, "thresholds": {}}}, path)
    assert load_raw(path) == {"web_port": 9}


def test_edit_classifiers_drops_a_score_left_out_and_keeps_its_neighbors_note(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "classifiers:\n  a:\n    thresholds:\n      # mine\n      leak: 0.2\n"
        "      spend: 0.3\n"
    )

    edit_classifiers({}, {"a": {"thresholds": {"leak": 0.4}}}, path)

    assert path.read_text() == (
        "classifiers:\n  a:\n    thresholds:\n      # mine\n      leak: 0.4\n"
    )


def test_edit_classifiers_a_shared_entry_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    text = "classifiers:\n  a: &s {threshold: 0.5}\n  b: *s\n"
    path.write_text(text)

    with pytest.raises(ConfigError, match="anchor"):
        edit_classifiers({}, {"a": {"threshold": 0.6}}, path)

    assert path.read_text() == text


def test_edit_classifiers_that_would_not_load_leaves_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(CLASSIFIERS_TEXT)

    with pytest.raises(ConfigError):
        edit_classifiers({}, {"a": {"threshold": 2}}, path)

    assert path.read_text() == CLASSIFIERS_TEXT


def test_a_block_changed_in_place_keeps_what_stands_around_it(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "tool_profiles:\n  p:\n    permissions:\n      # mine\n      chats: all\n"
        "\n    # below\n    allow: [reply]\n  q:\n    allow: [reply]\n"
        "    permissions: {internet: 'yes'}\n# end\n"
    )
    given = {"chats": "all", "internet": "yes", "files": None}
    edit_tool_profiles({"p": {"permissions": given}}, path=path)
    assert path.read_text().startswith(
        "tool_profiles:\n  p:\n    permissions:\n      # mine\n      chats: all\n"
        "      internet: 'yes'\n\n    # below\n    allow: [reply]\n"
    )
    edit_tool_profiles({"q": {"permissions": dict.fromkeys(given)}}, path=path)
    assert path.read_text().endswith("  q:\n    allow: [reply]\n# end\n")


def test_a_changed_last_block_keeps_the_comments_in_and_below_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    text = (
        "tool_profiles:\n  p:\n    allow: [reply]\n"
        "    permissions:  # mine\n      # why\n      chats: own  # note\n# below\n"
    )
    path.write_text(text)
    given = {"chats": "own", "internet": None, "files": "any"}
    edit_tool_profiles({"p": {"permissions": given}}, path=path)
    changed = text.replace("# note\n", "# note\n      files: any\n")
    assert path.read_text() == changed
    edit_tool_profiles({"p": {"permissions": {**given, "files": None}}}, path=path)
    assert path.read_text() == text
    edit_tool_profiles({"p": {"permissions": dict.fromkeys(given)}}, path=path)
    assert path.read_text() == "tool_profiles:\n  p:\n    allow: [reply]\n# below\n"


def test_a_block_with_a_comment_above_each_entry_keeps_them_all(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    text = (
        "tool_profiles:\n  p:\n    allow: [reply]\n    permissions:\n"
        "      # one\n      chats: all\n      # two\n      internet: ask\n"
        "      # three\n      files: own\n"
    )
    path.write_text(text)
    given = {"chats": "all", "internet": "ask", "files": "any"}
    edit_tool_profiles({"p": {"permissions": given}}, path=path)
    assert path.read_text() == text.replace("files: own", "files: any")
