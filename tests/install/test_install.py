"""Installer plumbing: wizard steps, service rendering, the cached update check.

The update *flow* itself lives in ``test_update.py``, against real git repos.
What is left here is the cached-verdict plumbing — a hook that must answer
without touching the network, however git misbehaves.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from chief.config import Config, load_config
from chief.home import chief_home, code_dir, instance_id
from chief.hooks.context import TurnContext
from chief.install import (
    updatecheck,
    wizard_steps,
)
from chief.install.cli import build_parser, parse_args
from chief.install.commands import ensure_config, main
from chief.install.lifecycle import wait_for_health
from chief.install.updatecheck import UpdateStatus
from chief.install.wizard import WizardIO, WizardResult, run_wizard

CONFIG = "budget:\n  cap_usd: 0\n  warn_ratio: 0.8\n"


def test_the_wizard_command_writes_to_the_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[Path] = []

    def recording_wizard(**kwargs: Any) -> WizardResult:
        written.extend(kwargs[key].resolve() for key in ("secrets_dir", "config_path"))
        return WizardResult("set", "set", "set", "set", "set")

    monkeypatch.setattr("chief.install.commands.run_wizard", recording_wizard)
    monkeypatch.chdir(tmp_path)
    assert main(["wizard", "--non-interactive"]) == 0
    instance = chief_home().resolve()
    assert written == [instance / "secrets", instance / "config.yaml"]
    template = code_dir() / "config.default.yaml"
    assert (instance / "config.yaml").read_text() == template.read_text()
    assert not (tmp_path / "config.yaml").exists()


def test_the_wizard_takes_answers_on_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """sudo logs the variables it is asked to keep, so secrets can't go that way."""
    given = StringIO("CHIEF_OWNER_PASSWORD=a=b secret\n\nnoise\n")
    monkeypatch.setattr("sys.stdin", given)
    assert main(["wizard", "--non-interactive", "--env-stdin"]) == 0
    saved = chief_home() / "secrets" / "web_password"
    assert saved.read_text() == "a=b secret\n"


def test_relative_path_arguments_resolve_where_they_were_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The command moves into the instance before it runs.
    monkeypatch.chdir(tmp_path)
    args = build_parser().parse_args(["account", "--tree", "t", "--report", "r"])
    assert (args.tree, args.report) == (tmp_path / "t", tmp_path / "r")
    update_args = build_parser().parse_args(["update"])
    assert update_args.repo == code_dir()


def test_compact_subcommand_reports_a_dead_daemon(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No daemon listening on the socket → the one-shot client fails cleanly
    # with a non-zero exit rather than a traceback.
    # Use /tmp directly: pytest's deep tmp_path exceeds macOS's 104-char AF_UNIX limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        sock_path = os.path.join(td, "no.sock")
    rc = main(["compact", "+15551234567", "--socket", sock_path])
    assert rc == 1
    assert "is chief running?" in capsys.readouterr().err


def test_compact_subcommand_sends_the_thread_and_focus_to_the_daemon(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[str] = []

    async def fake_send(socket_path: str, thread: str, text: str) -> str:
        sent.append(text)
        return "compacted 40 messages into 11"

    monkeypatch.setattr("chief.install.commands.send_once", fake_send)
    assert main(["compact", "+15551234567", "--socket", "x"]) == 0
    assert main(["compact", "+15551234567", "the", "tax", "work", "--socket", "x"]) == 0
    assert sent == [
        "/compact thread=+15551234567",
        "/compact thread=+15551234567 the tax work",
    ]
    assert "compacted 40 messages" in capsys.readouterr().out


def _sent_words(sent: list[str]) -> list[list[str]]:
    """The words each forwarded command carried, read back from the wire text."""
    return [json.loads(text.split(" ", 1)[1]) for text in sent]


def test_owner_commands_send_their_words_as_given(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[str] = []

    async def fake_send(socket_path: str, thread: str, text: str) -> str:
        sent.append(text)
        return "squad site created"

    monkeypatch.setattr("chief.install.commands.send_once", fake_send)
    assert main(["squad", "new", "site", "--members", "a,b"]) == 0
    assert main(["session", "list", "--json"]) == 0
    assert sent == [
        '/squad ["new", "site", "--members", "a,b"]',
        '/session ["list", "--json"]',
    ]
    assert "squad site created" in capsys.readouterr().out


def test_names_and_messages_with_quotes_dashes_and_newlines_arrive_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def fake_send(socket_path: str, thread: str, text: str) -> str:
        sent.append(text)
        return "session bob created"

    monkeypatch.setattr("chief.install.commands.send_once", fake_send)
    long_message = "x" * 80_000 + "\n--end “quoted” — dash"
    argvs = [
        ["new", "bob's site", "--message", 'say "hi"\n--now —please'],
        ["new", "bob", "--message", long_message],
        ["new", "--leading-dash"],
    ]
    for argv in argvs:
        assert main(["session", *argv]) == 0
    assert _sent_words(sent) == argvs


def test_a_refused_owner_command_exits_non_zero_with_the_reason_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_send(socket_path: str, thread: str, text: str) -> str:
        return "error: only the owner can change squads"

    monkeypatch.setattr("chief.install.commands.send_once", fake_send)
    assert main(["squad", "delete", "site"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "only the owner can change squads" in captured.err


def test_an_owner_command_with_no_daemon_says_it_cant_reach_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["session", "list"]) == 1
    assert "can't reach daemon" in capsys.readouterr().err


def test_parse_args_keeps_forwarded_words_and_tolerates_no_arguments() -> None:
    args = parse_args(["session", "new", "bob", "--model", "-h"])
    assert (args.command, args.words) == ("session", ["new", "bob", "--model", "-h"])
    with pytest.raises(SystemExit):
        parse_args([])


def test_ensure_config_keeps_existing_config(tmp_path: Path) -> None:
    # config.yaml is install-local state: the wizard edits it in place, so a
    # re-run must never clobber the owner's configured values.
    template = tmp_path / "config.default.yaml"
    template.write_text(CONFIG)
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 25\n")
    assert ensure_config(config, template) is False
    assert "cap_usd: 25" in config.read_text()


def make_io(
    answers: list[str] | None = None, secrets: list[str] | None = None
) -> tuple[WizardIO, list[str]]:
    said: list[str] = []
    prompts = iter(answers or [])
    hidden = iter(secrets or [])
    return (
        WizardIO(
            prompt=lambda _: next(prompts),
            prompt_secret=lambda _: next(hidden, ""),
            say=said.append,
        ),
        said,
    )


@pytest.mark.parametrize(
    ("before", "answers", "env", "status", "after"),
    [
        ("", ["25", ""], None, "set", wizard_steps.DEFAULT_UPDATE_SPEC),
        ("", ["25", "n"], None, "skipped", ""),
        ("0 4 * * *", [], {}, "kept", "0 4 * * *"),
        ("", [], {"CHIEF_UPDATE_SCHEDULE": "30 2 * * 0"}, "set", "30 2 * * 0"),
    ],
    ids=["offered", "declined", "kept", "from-env"],
)
def test_wizard_update_schedule(
    tmp_path: Path,
    before: str,
    answers: list[str],
    env: dict[str, str] | None,
    status: str,
    after: str,
) -> None:
    """Install offers it; chief owns it from then on. ``env`` None = interactive."""
    config = tmp_path / "config.yaml"
    head = CONFIG + "update:\n  autonomy: clean-only\n"
    config.write_text(f'{head}  schedule: "{before}"\n')
    io, _ = make_io(answers=answers, secrets=["p" * 8, "p" * 8, "sk-or-a"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=env is None,
        env=env or {},
        validate=lambda key: None,
    )
    assert result.auto_update == status
    loaded = load_config(config)
    assert (loaded.update_schedule, loaded.update_autonomy) == (after, "clean-only")


def test_wizard_interactive_sets_everything(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, _ = make_io(answers=["25"], secrets=["hunter22", "hunter22", "sk-or-abc"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert (result.password, result.model_auth, result.budget) == (
        "set",
        "set",
        "set",
    )
    assert (tmp_path / "secrets" / "web_password").read_text() == "hunter22\n"
    assert (tmp_path / "secrets" / "openrouter_api_key").read_text() == "sk-or-abc\n"
    assert "cap_usd: 25" in config.read_text()
    assert "warn_ratio: 0.8" in config.read_text()


def test_wizard_rerun_keeps_existing_state(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 25\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "web_password").write_text("x")
    (secrets / "openrouter_api_key").write_text("y")
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: "should never be called",
    )
    assert (result.password, result.model_auth, result.budget) == (
        "kept",
        "kept",
        "kept",
    )


def test_wizard_headless_reads_env(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={
            "CHIEF_OWNER_PASSWORD": "longenough",
            "CHIEF_OPENROUTER_KEY": "sk-or-env",
            "CHIEF_TYPESAFE_KEY": "ts-env",
            "CHIEF_BUDGET_CAP": "10",
        },
        validate=lambda key: None,
    )
    assert (result.password, result.model_auth, result.budget) == (
        "set",
        "set",
        "set",
    )
    assert "cap_usd: 10" in config.read_text()
    saved = {
        path.name: (path.read_text(), path.stat().st_mode & 0o777)
        for path in (tmp_path / "secrets").iterdir()
    }
    assert saved == {
        "web_password": ("longenough\n", 0o600),
        "openrouter_api_key": ("sk-or-env\n", 0o600),
        "typesafe_api_key": ("ts-env\n", 0o600),
    }


@pytest.mark.parametrize(
    ("password", "status"), [("7 chars", "skipped"), ("8 chars!", "set")]
)
def test_a_headless_password_below_the_minimum_is_not_saved(
    tmp_path: Path, password: str, status: str
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={"CHIEF_OWNER_PASSWORD": password},
        validate=lambda key: None,
    )
    assert result.password == status
    assert (tmp_path / "secrets" / "web_password").exists() is (status == "set")


def test_wizard_asks_again_for_a_short_or_mistyped_password(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    typed = ["short", "longenough", "l0ngenough", "longenough", "longenough", "sk-or"]
    io, _ = make_io(answers=[""], secrets=typed)
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert (result.password, result.model_auth) == ("set", "set")
    assert (tmp_path / "secrets" / "web_password").read_text() == "longenough\n"


def test_wizard_rejected_key_retries(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 5\n")
    verdicts = iter(["OpenRouter rejected the key", None])
    io, said = make_io(secrets=["pw12345678", "pw12345678", "bad", "good"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: next(verdicts),
    )
    assert result.model_auth == "set"
    assert (tmp_path / "secrets" / "openrouter_api_key").read_text() == "good\n"
    assert any("rejected" in line for line in said)


def test_wizard_typesafe_key_is_optional(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    secrets = tmp_path / "secrets"
    io, said = make_io(
        answers=["", ""], secrets=["pw12345678", "pw12345678", "sk-or", "ts-key"]
    )
    result = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert result.screen == "set"
    assert (secrets / "typesafe_api_key").read_text() == "ts-key\n"
    rerun, _ = make_io(answers=[""])  # the budget cap is still unset
    again = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=rerun,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert again.screen == "kept"


def test_wizard_skipped_typesafe_says_who_answers(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, said = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={"CHIEF_OPENROUTER_KEY": "sk"},
        validate=lambda k: None,
    )
    assert result.screen == "skipped"
    assert any("models.classifier_backup" in line for line in said)
    headless, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "s2",
        config_path=config,
        io=headless,
        interactive=False,
        env={"CHIEF_TYPESAFE_KEY": "ts-env"},
        validate=lambda k: None,
    )
    assert (tmp_path / "s2" / "typesafe_api_key").read_text() == "ts-env\n"


# --- update check -----------------------------------------------------------
# The hook must never put git between the owner and a reply: it answers from
# the cache and refreshes behind the turn. Every test below pins one half of
# that split, or a way git can fail without the daemon noticing.


def _cache(tmp_path: Path, *, current: str, latest: str, age: float = 0.0) -> Path:
    path = tmp_path / "update_status.json"
    path.write_text(
        json.dumps(
            {
                "current": current,
                "latest": latest,
                "checked_at": time.time() - age,
            }
        )
    )
    return path


def _turn() -> TurnContext:
    return TurnContext(
        user_text="hi", messages=[], sender="owner", thread_key="t", channel="cli"
    )


async def _drain() -> None:
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending)


@pytest.mark.parametrize(
    ("status", "says"),
    [
        (None, None),
        (("v0.4.0", "v0.4.0"), None),
        (("v0.3.0", "v0.4.0"), ("v0.3.0", "v0.4.0", "self-update")),
        (("", "v0.4.0"), ("untagged commit", "v0.4.0")),
    ],
    ids=["unknown", "current", "behind", "untagged"],
)
def test_the_update_notice(
    status: tuple[str, str] | None, says: tuple[str, ...] | None
) -> None:
    line = updatecheck.notice(status and UpdateStatus(*status, time.time()))
    if says is None:
        assert line is None
    else:
        assert line is not None and all(part in line for part in says)


def test_read_status_treats_corrupt_or_missing_cache_as_no_news(
    tmp_path: Path,
) -> None:
    assert updatecheck.read_status(tmp_path / "nope.json") is None
    corrupt = tmp_path / "update_status.json"
    corrupt.write_text("{not json")
    assert updatecheck.read_status(corrupt) is None
    corrupt.write_text('{"latest": "v1.0.0"}')  # well-formed JSON, wrong shape
    assert updatecheck.read_status(corrupt) is None


def test_refresh_returns_none_when_git_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unbounded git call once wedged the daemon; a slow one must read as
    # "no news", never as an exception escaping into the caller.
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 20)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert (
        updatecheck.refresh(tmp_path, source="/s", status_path=tmp_path / "s.json")
        is None
    )


def test_refresh_returns_none_when_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "update_status.json"

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert updatecheck.refresh(tmp_path, source="/s", status_path=path) is None
    assert not path.exists()


async def test_session_start_answers_from_cache_without_touching_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    calls: list[list[str]] = []

    def record(cmd: list[str], **kwargs: object) -> None:
        calls.append(cmd)

    monkeypatch.setattr(subprocess, "run", record)
    hook = updatecheck.session_start_notice(
        tmp_path,
        source="/s",
        status_path=_cache(tmp_path, current="v0.3.0", latest="v0.4.0"),
    )
    line = await hook(_turn())
    assert line is not None and "v0.4.0" in line
    await _drain()
    assert calls == []  # fresh cache: no refresh scheduled at all


async def test_concurrent_sessions_do_not_stampede_the_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    refreshes: list[Path] = []

    def counting_refresh(
        repo_dir: Path, *, source: str, status_path: Path
    ) -> UpdateStatus | None:
        refreshes.append(repo_dir)
        return None

    monkeypatch.setattr(updatecheck, "refresh", counting_refresh)
    hook = updatecheck.session_start_notice(
        tmp_path, source="/s", status_path=tmp_path / "missing.json"
    )
    assert await hook(_turn()) is None
    assert await hook(_turn()) is None
    await _drain()
    assert len(refreshes) == 1


async def test_default_status_path_is_anchored_to_the_repo_not_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative default once let a background refresh land after cwd moved and
    overwrite another install's verdict."""
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    refreshed: list[Path] = []

    def recording_refresh(
        repo_dir: Path, *, source: str, status_path: Path
    ) -> UpdateStatus | None:
        refreshed.append(status_path)
        return None

    monkeypatch.setattr(updatecheck, "refresh", recording_refresh)
    box, elsewhere = tmp_path / "box", tmp_path / "elsewhere"
    (box / "data").mkdir(parents=True)
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    hook = updatecheck.session_start_notice(box, source="/s")
    assert await hook(_turn()) is None  # no cache under the box yet
    await _drain()
    assert refreshed == [box / "data" / "update_status.json"]
    _cache(box / "data", current="v0.3.0", latest="v0.4.0")
    assert await hook(_turn()) is not None  # read from the box, not the cwd


def test_update_step_edits_only_the_update_blocks_schedule(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        'backups:\n  schedule: ""\nupdate:\n  autonomy: clean-only\n  schedule: ""\n'
    )
    io = WizardIO(say=lambda _: None)
    result = wizard_steps.update_step(
        config, io, interactive=False, env={"CHIEF_UPDATE_SCHEDULE": "0 9 * * *"}
    )
    assert result == "set"
    assert config.read_text() == (
        'backups:\n  schedule: ""\nupdate:\n  autonomy: clean-only\n'
        '  schedule: "0 9 * * *"\n'
    )


def _install_sh(tmp_path: Path, *flags: str) -> "subprocess.CompletedProcess[str]":
    """Run the real script with no terminal, where sudo wants a password."""
    for name, code in (("uv", 0), ("sudo", 1)):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\necho {name} >> {tmp_path}/calls\nexit {code}\n")
        stub.chmod(0o755)
    return subprocess.run(
        ["bash", str(code_dir() / "install.sh"), *flags],
        env={"HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        start_new_session=True,  # no terminal to ask in, wherever the tests run
    )


def test_install_sh_says_single_user_is_gone(tmp_path: Path) -> None:
    result = _install_sh(tmp_path, "--single-user")
    assert result.returncode == 1
    assert "always runs as its own account" in result.stderr
    assert not (tmp_path / "calls").exists()


def test_install_sh_without_a_terminal_stops_when_sudo_wants_a_password(
    tmp_path: Path,
) -> None:
    result = _install_sh(tmp_path)
    assert result.returncode == 1
    assert "in a terminal" in result.stderr
    # Nothing was set up: sudo was only asked whether it needs a password, and on a
    # Mac, which always needs a terminal, not even that.
    calls = tmp_path / "calls"
    if sys.platform == "darwin":
        assert not calls.exists()
    else:
        assert calls.read_text() == "sudo\n"


class _Page(BaseHTTPRequestHandler):
    """A web UI that names the instance in ``serves`` when asked."""

    serves = ""

    def do_GET(self) -> None:
        self.send_response(200 if self.path == "/instance" else 303)
        self.end_headers()
        self.wfile.write(self.serves.encode())

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_only_this_chiefs_web_ui_counts_as_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another chief on the same port once answered for one that never started."""
    with HTTPServer(("127.0.0.1", 0), _Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        monkeypatch.setattr(_Page, "serves", instance_id(Path("/home/other/.chief")))
        assert not wait_for_health(url, timeout=0.3, interval=0.05)
        monkeypatch.setattr(_Page, "serves", instance_id(chief_home()))
        assert wait_for_health(url, timeout=5)
        server.shutdown()


@pytest.mark.parametrize("owner", ["root", "4242", "somebody"])
def test_bootstrap_only_reuses_a_clone_that_has_an_account(
    tmp_path: Path, owner: str
) -> None:
    clone = tmp_path / "chief"
    (clone / ".git").mkdir(parents=True)
    script = f"""
        source {code_dir() / "bootstrap.sh"}
        owner_of() {{ echo {owner}; }}
        id() {{ [ "$1" = somebody ]; }}
        sudo() {{ "$@"; }}
        set_aside {clone}
    """
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)
    left = sorted(path.name for path in tmp_path.iterdir())
    if owner == "somebody":
        assert left == ["chief"]
    else:
        assert len(left) == 1 and left[0].startswith("chief.old-")


def test_chief_update_refuses_a_config_it_could_not_start_from(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (chief_home() / "config.yaml").write_text(
        "provider_aliases:\n  opus: {backend: typo, model: m}\n"
    )
    updated: list[dict[str, object]] = []

    def fake_update(**kwargs: object) -> int:
        updated.append(kwargs)
        return 0

    monkeypatch.setattr("chief.install.commands.update_box", fake_update)
    assert main(["update"]) == 1
    assert updated == []
    assert "provider_aliases.opus.backend" in capsys.readouterr().err


def test_chief_update_checks_the_config_then_updates_from_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (chief_home() / "config.yaml").write_text("update:\n  source: /srv/releases\n")
    sources: list[object] = []

    def fake_update(**kwargs: object) -> int:
        config = kwargs["config"]
        assert isinstance(config, Config)
        sources.append(config.update_source)
        return 0

    monkeypatch.setattr("chief.install.commands.update_box", fake_update)
    assert main(["update"]) == 0
    assert sources == ["/srv/releases"]
