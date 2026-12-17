"""Daemon e2e: every turn that edits the instance is one commit, and
``/rollback`` restores it (#360)."""

from pathlib import Path

import pytest

from chief.gitrun import run_git
from chief.home import chief_home
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import FakeProvider, text_turn, tool_turn


def git(*args: str) -> str:
    done = run_git(chief_home(), *args, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def commits() -> list[str]:
    return git("log", "--format=%h %s").splitlines()


def assert_nothing_private_tracked() -> None:
    for name in git("ls-files").splitlines():
        assert not name.startswith("secrets/"), name
        assert not name.endswith((".db", ".log")), name


async def test_turns_commit_and_rollback_restores(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = chief_home()
    monkeypatch.chdir(home)  # the file tools write into the instance
    for name in ("secrets/k", "data/t.db", "data/chief.log"):
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_text("private")

    def write(path: str, content: str, call_id: str) -> list:  # type: ignore[type-arg]
        return tool_turn("write_file", {"path": path, "content": content}, call_id)

    provider = FakeProvider(
        [
            write("notes.md", "v1", "1"),
            text_turn("ok"),
            text_turn("hi"),
            write("notes.md", "v2", "2"),
            write("other.md", "o", "3"),
            text_turn("ok"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("write_file",))
    app, streams = await boot(config, provider)

    async def say(text: str) -> str:
        send_frame(streams, text)
        final = (await read_finals(streams, 1))[0]["text"]
        # The commit lands after the reply; the thread lock is held until it has.
        async with (
            await app.dispatcher._manager.get_or_create("cli:t1", "socket")
        ).lock:
            assert_nothing_private_tracked()
        return str(final)

    try:
        baseline = len(commits())
        await say("write v1")
        assert len(commits()) == baseline + 1
        assert commits()[0].endswith(" cli:t1: write v1")
        await say("just chat")
        assert len(commits()) == baseline + 1, git("show", "--stat", "HEAD")
        await say("write v2")
        assert len(commits()) == baseline + 2
        sha = commits()[0].split()[0]

        await say(f"/rollback {sha} notes.md")
        assert (home / "notes.md").read_text() == "v1"
        assert (home / "other.md").exists()
        await say(f"/rollback {sha}")
        assert not (home / "other.md").exists()
        assert (home / "notes.md").read_text() == "v1"
    finally:
        await shutdown(app, streams)
