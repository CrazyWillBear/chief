"""SkillsPoller: one shared loop that keeps the skills index current."""

import logging
from pathlib import Path

import pytest

from chief.skills import SKILLS_POLL_SECONDS, SkillLibrary, SkillsPoller
from tests.mcpclient.test_mcp_oauth import eventually
from tests.subagents.test_skills_subagents import write_skill


def test_the_interval_defaults_to_the_module_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert SKILLS_POLL_SECONDS == 5.0
    monkeypatch.setattr("chief.skills.SKILLS_POLL_SECONDS", 0.25)
    assert SkillsPoller(SkillLibrary(tmp_path))._interval == 0.25


async def test_a_running_poller_shows_a_new_skill_without_a_restart(
    tmp_path: Path,
) -> None:
    library = SkillLibrary(tmp_path / "skills")
    library.refresh()
    poller = SkillsPoller(library, interval=0.01)
    poller.start()
    try:
        write_skill(tmp_path / "skills", "wave", "Wave hello.")
        await eventually(lambda: "- wave: Wave hello." in library.prompt_lines())
    finally:
        await poller.stop()


async def test_stop_before_start_is_a_no_op(tmp_path: Path) -> None:
    poller = SkillsPoller(SkillLibrary(tmp_path / "skills"), interval=0.01)
    await poller.stop()
    assert poller._task is None


async def test_stop_cancels_the_loop_and_its_task_is_done(tmp_path: Path) -> None:
    poller = SkillsPoller(SkillLibrary(tmp_path / "skills"), interval=0.01)
    poller.start()
    task = poller._task
    await poller.stop()
    assert task is not None
    assert task.done()
    assert task.cancelled()


async def test_a_failing_refresh_is_logged_and_the_loop_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    library = SkillLibrary(tmp_path / "skills")
    real_refresh = library.refresh
    passes = 0

    def flaky_refresh() -> bool:
        nonlocal passes
        passes += 1
        if passes == 1:
            raise OSError("skills dir went away")
        return real_refresh()

    monkeypatch.setattr(library, "refresh", flaky_refresh)
    poller = SkillsPoller(library, interval=0.01)
    poller.start()
    try:
        await eventually(lambda: passes >= 3)
    finally:
        await poller.stop()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
