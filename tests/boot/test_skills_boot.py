"""Skills through build_app: a SKILL.md changed mid-session reaches the next turn."""

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.boot.app import build_app
from chief.skills import SkillsPoller
from tests.boot.test_app import (
    Streams,
    boot,
    make_config,
    read_finals,
    send_frame,
    shutdown,
)
from tests.fakes import FakeProvider, text_turn
from tests.subagents.test_skills_subagents import write_skill


async def turn_until(
    streams: Streams,
    provider: FakeProvider,
    check: Callable[[str], bool],
) -> str:
    """Run turns until the system message the model was sent passes ``check``.

    The poll is asynchronous, so the first turn after an edit may still carry the
    old index. Each retry is a real turn, so the wait is on what the model gets.
    """
    async with asyncio.timeout(5):
        while True:
            send_frame(streams, "hi", thread="t1")
            await read_finals(streams, 1)
            system: str = provider.calls[-1][0]["content"]
            if check(system):
                return system
            await asyncio.sleep(0.01)


async def test_a_skill_added_edited_and_removed_mid_session_reaches_the_next_turn(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.skills.SKILLS_POLL_SECONDS", 0.01)
    skills_dir = tmp_path / "skills"
    config = make_config(tmp_path, sock_path, skills_dir=skills_dir)
    provider = FakeProvider([text_turn("ok") for _ in range(500)])
    app, streams = await boot(config, provider)
    try:
        before = await turn_until(streams, provider, lambda system: True)
        assert "- newskill:" not in before

        write_skill(skills_dir, "newskill", "First description.")
        added = await turn_until(
            streams, provider, lambda s: "- newskill: First description." in s
        )
        assert "<skills>" in added

        write_skill(skills_dir, "newskill", "Second description.")
        edited = await turn_until(
            streams, provider, lambda s: "- newskill: Second description." in s
        )
        assert "First description." not in edited

        shutil.rmtree(skills_dir / "newskill")
        await turn_until(streams, provider, lambda s: "newskill" not in s)
    finally:
        await shutdown(app, streams)


async def test_one_skills_poller_starts_and_stops_with_the_daemon(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, skills_dir=tmp_path / "skills")
    app = await build_app(config, provider=FakeProvider([]))
    assert isinstance(app.skills_poller, SkillsPoller)
    await app.start()
    task = app.skills_poller._task
    try:
        assert task is not None and not task.done()
    finally:
        await app.stop()
    assert task is not None and task.done()
