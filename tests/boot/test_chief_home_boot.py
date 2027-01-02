"""The daemon boots from an instance outside the checkout (#357).

The real ``amain`` runs with ``CHIEF_HOME`` in a temp dir and the cwd somewhere
else; only the model provider is faked.
"""

import asyncio
import json
import os
import signal
import socket
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from sse_starlette.sse import AppStatus

from chief import entrypoint, stale_copies
from chief.adapters.base import OWNER, SYSTEM, Message
from chief.approval_tools import outcome_pair
from chief.boot import app as boot_app
from chief.gate_outcomes import Outcome
from chief.home import code_dir
from chief.restart.inflight import INFLIGHT_FILE
from tests.boot.test_app import Streams, read_finals, send_frame
from tests.fakes import FakeProvider, text_turn


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _notice(checked: list[tuple[Path, Path]], repo_dir: Path, status_path: Path) -> Any:
    checked.append((repo_dir, status_path))

    async def hook(turn: object) -> None:
        return None

    return hook


async def _connect(path: Path, daemon: "asyncio.Task[None]") -> Streams:
    for _ in range(500):
        if daemon.done():
            daemon.result()
        try:
            return await asyncio.open_unix_connection(str(path))
        except OSError:
            await asyncio.sleep(0.02)
    raise AssertionError("the daemon never opened its socket")


async def test_the_daemon_boots_from_chief_home(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(elsewhere)
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\nmax_concurrent_sessions: 3\n",
    )
    _write(home / "secrets/web_password", "from-the-instance\n")
    _write(
        home / "skills/e2e-probe/SKILL.md",
        "---\nname: e2e-probe\ndescription: probe\n---\nbody\n",
    )
    provider = FakeProvider([text_turn("hi")])
    booted: list[boot_app.App] = []
    build = boot_app.build_app

    async def build_with_fake(config: Any) -> boot_app.App:
        booted.append(await build(config, provider=provider))
        return booted[-1]

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    checked: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        "chief.boot.hooks.session_start_notice",
        lambda repo_dir, *, source, status_path: _notice(
            checked, repo_dir, status_path
        ),
    )
    # The SIGTERM below latches this process-wide flag, which would end every
    # later SSE response; monkeypatch puts it back.
    monkeypatch.setattr(AppStatus, "should_exit", False)
    # An older release ran since the last boot of this one.
    note = tmp_path / "note"
    note.touch()
    monkeypatch.setattr(entrypoint, "old_layout_note", lambda repo_dir: note)
    code_before = sorted(code_dir().iterdir())

    daemon = asyncio.create_task(entrypoint.amain())
    streams = await _connect(sock_path, daemon)
    try:
        send_frame(streams, "hello")
        (final,) = await read_finals(streams, 1)
        assert final["text"] == "hi"
    finally:
        streams[1].close()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)

    # The instance is in the old format: the boot makes its first profile.
    saved = yaml.safe_load((home / "config.yaml").read_text())
    assert saved["model_profiles"]["Everyday"]["model"] == "test-model"
    assert saved["default_profile"] == "Everyday"
    assert "models" not in saved  # it held nothing else, so it is gone
    config = booted[0].config
    assert config.web_password == "from-the-instance"
    assert config.max_concurrent_sessions == 3
    assert (home / "data/state/chief.db").exists()
    assert not note.exists()
    assert (home / "skills/self-edit/SKILL.md").is_file()
    assert (home / "classifiers/injection-screen.md").is_file()
    assert "e2e-probe" in json.dumps(provider.calls[0])
    assert sorted(code_dir().iterdir()) == code_before
    assert not list(elsewhere.iterdir())
    # Git runs in the checkout; its cached verdict belongs to the instance.
    assert checked == [(code_dir(), home / "data/state/update_status.json")]


#: The real functions, captured before any test patches them: a test may boot twice.
_REAL_BUILD_APP = boot_app.build_app
_REAL_REPORT = stale_copies.report_stale_copies
JUDGE = "classifiers/tool-approval.md"
SHIPPED_JUDGE = "packages/auto-tool-approval/classifiers/tool-approval.md"
#: The judge before #426: ALLOW/DENY, and the last version that predates it.
BEFORE_SCORED_JUDGE = "0a02900"
SWARM = "skills/swarm/SKILL.md"
SHIPPED_SWARM = "core-skills/swarm/SKILL.md"
#: The last commit that still shipped the swarm skill, before squads replaced it.
BEFORE_SQUADS = "376d558"


def _file_at(rev: str, path: str = SHIPPED_JUDGE) -> bytes:
    shown = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        cwd=code_dir(),
        capture_output=True,
        check=False,
    )
    if shown.returncode:
        pytest.skip(f"{rev} is not in this checkout's history")
    return shown.stdout


async def _daemon_up(
    home: Path,
    sock_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    look: Callable[[boot_app.App], Awaitable[None]] | None = None,
    provider: FakeProvider | None = None,
) -> None:
    """Boot the real ``amain`` over ``home``, let ``look`` see it, then stop it.

    ``look`` runs once boot-time work is done: the resumed turns have finished
    and the stale-copy report has run. The stop waits for that too, so the
    SIGTERM never reaches the default handler and kills the test process.
    """
    monkeypatch.setenv("CHIEF_HOME", str(home))
    for name in ("CHIEF_WEB_PASSWORD", "OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    _write(
        home / "config.yaml",
        f"models:\n  default: test-model\nsocket_path: {sock_path}\n"
        f"web_port: {_free_port()}\nmax_concurrent_sessions: 3\n",
    )
    _write(home / "secrets/web_password", "from-the-instance\n")
    if provider is None:
        provider = FakeProvider([])
    booted: list[boot_app.App] = []

    async def build_with_fake(config: Any) -> boot_app.App:
        booted.append(await _REAL_BUILD_APP(config, provider=provider))
        return booted[-1]

    monkeypatch.setattr(boot_app, "build_app", build_with_fake)
    monkeypatch.setattr(entrypoint, "old_layout_note", lambda repo_dir: None)
    monkeypatch.setattr(AppStatus, "should_exit", False)
    reported = asyncio.Event()

    async def report_then_set(
        app: boot_app.App, data_dir: Path, kept: Any, home: Path
    ) -> None:
        try:
            await _REAL_REPORT(app, data_dir, kept, home)
        finally:
            reported.set()

    monkeypatch.setattr(stale_copies, "report_stale_copies", report_then_set)

    daemon = asyncio.create_task(entrypoint.amain())
    waiting = asyncio.create_task(reported.wait())
    done, _ = await asyncio.wait(
        {daemon, waiting}, timeout=60, return_when=asyncio.FIRST_COMPLETED
    )
    waiting.cancel()
    if daemon in done:
        daemon.result()
    assert reported.is_set(), "the daemon never finished booting"
    try:
        if look is not None:
            await look(booted[0])
    finally:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(daemon, 10)


async def test_an_unedited_older_judge_is_replaced_at_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    (home / JUDGE).parent.mkdir(parents=True)
    (home / JUDGE).write_bytes(_file_at(BEFORE_SCORED_JUDGE))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_bytes() == (code_dir() / SHIPPED_JUDGE).read_bytes()


async def test_an_edited_judge_is_left_alone_at_boot(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    _write(home / JUDGE, "the owner's own threshold\n")

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_text() == "the owner's own threshold\n"


async def test_no_registry_entry_leaves_an_old_judge_alone(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    old = _file_at(BEFORE_SCORED_JUDGE)
    (home / JUDGE).parent.mkdir(parents=True)
    (home / JUDGE).write_bytes(old)

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert (home / JUDGE).read_bytes() == old


async def test_an_edited_judge_is_kept_and_the_owner_told_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    _write(home / JUDGE, "the owner's own threshold\n")
    told: list[int] = []

    async def count_notices(app: boot_app.App) -> None:
        history = await app.store.load("web:main")
        told.append(sum(f"`{JUDGE}` is out of date" in str(m) for m in history))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)
    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)

    assert told == [1, 1]
    assert (home / JUDGE).read_text() == "the owner's own threshold\n"
    assert (home / "data/state/stale-copies.json").is_file()


async def test_an_unedited_swarm_skill_is_removed_at_boot_and_squads_seeded(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / SWARM).parent.mkdir(parents=True)
    (home / SWARM).write_bytes(_file_at(BEFORE_SQUADS, SHIPPED_SWARM))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch)

    assert not (home / SWARM).exists()
    assert (home / "skills/squads/SKILL.md").is_file()


async def test_an_edited_swarm_skill_is_kept_and_the_owner_told_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write(home / SWARM, "the owner's own swarm\n")
    told: list[int] = []

    async def count_notices(app: boot_app.App) -> None:
        history = await app.store.load("web:main")
        told.append(sum(f"no longer ships `{SWARM}`" in str(m) for m in history))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)
    await _daemon_up(home, sock_path, tmp_path, monkeypatch, count_notices)

    assert told == [1, 1]
    assert (home / SWARM).read_text() == "the owner's own swarm\n"


async def test_an_owed_outcome_is_answered_before_the_stale_copy_notice(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An approval's outcome the last process died before answering. The resumed
    # turn must see the pair last, so the notice waits until it has replied.
    home = tmp_path / "home"

    async def owe_an_outcome(app: boot_app.App) -> None:
        assert app.inflight is not None
        pair = outcome_pair(1, Outcome("approved", "approved #1: shell ls: done"))
        await app.store.append("web:main", pair)
        app.inflight.track("web:main", "web", SYSTEM, "")

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, owe_an_outcome)

    _write(home / "data/installed.yaml", "auto-tool-approval:\n  source: bundled\n")
    _write(home / JUDGE, "the owner's own threshold\n")
    history: list[dict[str, Any]] = []

    async def read_history(app: boot_app.App) -> None:
        history.extend(await app.store.load("web:main"))

    provider = FakeProvider([text_turn("done")])
    await _daemon_up(
        home, sock_path, tmp_path, monkeypatch, read_history, provider=provider
    )

    assert [m["role"] for m in history] == [
        "assistant",
        "tool",
        "assistant",
        "assistant",
    ]
    assert history[2]["content"] == "done"
    assert f"`{JUDGE}` is out of date" in history[3]["content"]


async def test_a_message_sent_during_boot_waits_behind_the_one_owed(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"

    async def owe_a_turn(app: boot_app.App) -> None:
        assert app.inflight is not None
        app.inflight.track("web:main", "web", OWNER, "asked before the crash")

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, owe_a_turn)

    early: list[asyncio.Task[None]] = []
    real_deliver = entrypoint.deliver_subagent_notices

    async def send_before_the_replay(app: boot_app.App, data_dir: Path) -> None:
        # The adapters are up and the owed message has not started yet.
        message = Message("web", OWNER, "web:main", "sent while booting")
        early.append(asyncio.create_task(app.dispatcher.handle(message)))
        # Held, it is still waiting when this gives up. Were it not held, this
        # is its chance to get ahead; a slow machine can only miss that.
        await asyncio.wait(early, timeout=0.5)
        await real_deliver(app, data_dir)

    # The last step the boot awaits before it starts the replays.
    monkeypatch.setattr(entrypoint, "deliver_subagent_notices", send_before_the_replay)
    said: list[str] = []

    async def read_history(app: boot_app.App) -> None:
        await asyncio.wait_for(early[0], 10)
        history = await app.store.load("web:main")
        said.extend(m["content"] for m in history if m["role"] == "user")

    provider = FakeProvider([text_turn("one"), text_turn("two")])
    await _daemon_up(
        home, sock_path, tmp_path, monkeypatch, read_history, provider=provider
    )

    assert said == ["asked before the crash", "sent while booting"]
    record = json.loads((home / "data" / INFLIGHT_FILE).read_text())
    assert not record, "an answered message is still owed"


async def test_a_fresh_instance_boots_with_the_starter_soul_in_its_prompt(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    provider = FakeProvider([text_turn("hi")])

    async def say_hello(app: boot_app.App) -> None:
        await app.dispatcher.handle(Message("web", OWNER, "web:main", "hello"))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, say_hello, provider)

    starter = (code_dir() / "core-memory/Soul.md").read_text().strip()
    assert (home / "data/memory/Soul.md").read_text().strip() == starter
    assert f"<soul>\n{starter}\n</soul>" in provider.calls[0][0]["content"]
    assert (home / "skills/soul/SKILL.md").is_file()


@pytest.mark.parametrize("exists", [True, False])
async def test_a_linked_agents_folder_is_replaced_before_seeding(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    home, theirs = tmp_path / "home", tmp_path / "theirs"
    if exists:
        _write(theirs / "owl.md", "---\nname: owl\n---\nHoot.\n")
    home.mkdir()
    (home / "agents").symlink_to(theirs)
    told: list[str] = []

    async def look(app: boot_app.App) -> None:
        told.append(json.dumps(await app.store.load("web:main")))

    await _daemon_up(home, sock_path, tmp_path, monkeypatch, look)

    assert not (home / "agents").is_symlink()
    assert (home / "agents/general.md").is_file()
    assert os.path.realpath(theirs) in told[0]
    assert "Copy your agents back" in told[0]
    assert theirs.exists() == exists
    if exists:
        assert os.listdir(theirs) == ["owl.md"]
