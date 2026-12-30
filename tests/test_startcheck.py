"""check_startable: the config errors a start would hit, found before anything stops."""

from pathlib import Path

import pytest

from chief.config import Config, ConfigError
from chief.startcheck import check_startable

KEY_ENV = "CHIEF_STARTCHECK_TEST_KEY"


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(KEY_ENV, raising=False)
    return tmp_path


def write_config(instance: Path, text: str) -> None:
    (instance / "config.yaml").write_text(text)


def test_an_alias_on_an_unknown_backend_names_its_key(instance: Path) -> None:
    write_config(instance, "provider_aliases:\n  opus: {backend: typo, model: m}\n")
    with pytest.raises(ConfigError, match=r"provider_aliases\.opus\.backend"):
        check_startable()


def test_bad_quiet_hours_name_their_key(instance: Path) -> None:
    write_config(instance, "quiet_hours: nonsense\n")
    with pytest.raises(ValueError, match="quiet_hours"):
        check_startable()


def test_an_unexpandable_blocked_path_names_its_key(instance: Path) -> None:
    write_config(instance, 'shell:\n  blocked_paths: ["~nosuchuser_xyz/a"]\n')
    with pytest.raises(ConfigError, match=r"shell\.blocked_paths"):
        check_startable()


def test_a_backend_whose_key_is_unset_still_starts(instance: Path) -> None:
    """Chief starts without a model key today, so the check must not ask for one."""
    write_config(
        instance,
        "provider_backends:\n"
        f"  proxy: {{base_url: 'http://127.0.0.1:8000/v1', api_key_env: {KEY_ENV}}}\n"
        "provider_aliases:\n  opus: {backend: proxy, model: m}\n",
    )
    config = check_startable()
    assert isinstance(config, Config)
    assert config.provider_aliases["opus"].backend == "proxy"
