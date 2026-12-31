"""Chief moves to its desktop between answers, not in the middle of one."""

import asyncio
from pathlib import Path

import pytest

from chief import handover
from chief.agent.restart_gate import RestartAfter
from chief.handover import WAITING
from chief.restart import give_way
from chief.restart.controller import RestartController
from chief.restart.give_way import GiveWay
from chief.restart.inflight import InflightLog
from chief.restart.notice import RestartNotice


def _no_update() -> bool:
    return False


def _desktop_waits(instance: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handover, "desktop_job_runs", lambda: True)
    (instance / WAITING).parent.mkdir(parents=True)
    (instance / WAITING).touch()


async def test_an_answer_goes_out_before_chief_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn ends before its answer is sent, and only then is its record gone."""
    _desktop_waits(tmp_path, monkeypatch)
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    inflight = InflightLog(tmp_path)
    await restart.enter_turn()
    ticket = inflight.track("t1", "web", "owner", "hi")
    ticket.started()
    inflight.track("t2", "web", "owner", "queued: the desktop's chief takes it")
    moving = asyncio.create_task(
        GiveWay(restart, inflight, tmp_path, _no_update).tick()
    )
    await asyncio.sleep(0.2)
    assert not restarts
    restart.leave_turn()
    await asyncio.sleep(0.3)
    assert not restarts
    ticket.done()
    await asyncio.wait_for(moving, 2)
    assert restarts == [True]


async def test_a_turn_that_runs_too_long_is_cut_like_in_any_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    monkeypatch.setattr(give_way, "DRAIN_TIMEOUT_SECONDS", 0.2)
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    await restart.enter_turn()  # an outcome's turn has no record
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update).tick()
    await asyncio.wait_for(move, 3)
    assert restarts == [True]


async def test_chief_moves_only_after_work_nothing_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approved push or payment would be cut in the middle, and stay so."""
    _desktop_waits(tmp_path, monkeypatch)
    monkeypatch.setattr(give_way, "DRAIN_TIMEOUT_SECONDS", 0.1)
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    with restart.outside_turn():
        await move.tick()
        await asyncio.wait_for(restart.enter_turn(), 1)  # and holds nothing up
        restart.leave_turn()
    assert not restarts
    await move.tick()
    assert restarts == [True]


async def test_commands_back_to_back_do_not_keep_chief_from_its_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    monkeypatch.setattr(give_way, "DRAIN_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(give_way, "OUTSIDE_SECONDS", 0.1)
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    with restart.outside_turn():
        await move.tick()
        assert not restarts
        await asyncio.sleep(0.15)
        await asyncio.wait_for(move.tick(), 3)
    assert restarts == [True]


async def test_chief_moves_only_after_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The desktop's chief would load new code without its dependencies."""
    _desktop_waits(tmp_path, monkeypatch)
    updating = [True, False]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, lambda: updating.pop(0))
    await move.tick()
    assert not restarts
    await move.tick()
    assert restarts == [True]
    assert "timed out" not in caplog.text  # nothing was running


async def test_a_command_that_starts_while_turns_end_puts_the_move_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the turn restarts chief too, and must not cut the command."""
    _desktop_waits(tmp_path, monkeypatch)
    restarts: list[bool] = []
    restart = RestartController(
        lambda: restarts.append(True), drain_timeout=0.1, instance_dir=tmp_path
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    async with RestartAfter(restart):
        await restart.enter_turn()
        moving = asyncio.create_task(move.tick())
        await asyncio.sleep(0.1)
        command = restart.outside_turn()
        command.__enter__()
        restart.leave_turn()
    await asyncio.wait_for(moving, 1)
    await asyncio.wait_for(restart.enter_turn(), 1)  # and holds nothing up
    restart.leave_turn()
    await asyncio.sleep(0.3)
    assert not restarts
    command.__exit__(None, None, None)
    await move.tick()
    assert restarts == [True]


async def _ready(asked: bool) -> bool:
    return True


async def test_chief_waits_for_running_subagents_before_it_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    caplog.set_level("INFO")
    running = ["sub:cli:t1: researching"]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    restart.set_subagent_wait(
        lambda: "\n".join(running),
        600,
        answering=lambda: False,
        updating=_no_update,
        ready=_ready,
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    await move.tick()
    await move.tick()
    assert restart.waiting() and not restarts
    assert caplog.text.count("chief's desktop is open") == 1  # asked once
    running.clear()
    await asyncio.sleep(0.3)
    assert restarts == [True]


async def test_a_handover_is_not_asked_again_while_the_config_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    startable = [False]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)

    async def check(asked: bool) -> bool:
        return startable[0]

    restart.set_subagent_wait(
        lambda: "", 600, answering=lambda: False, updating=_no_update, ready=check
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    await move.tick()
    await move.tick()
    assert restarts == [] and not restart.requested()
    await asyncio.wait_for(restart.enter_turn(), 1)  # turns are still admitted
    restart.leave_turn()
    startable[0] = True
    await move.tick()
    assert restarts == [True]


@pytest.mark.parametrize("late", [False, True])
async def test_a_handover_wait_ends_when_the_desktop_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    if late:
        monkeypatch.setattr(give_way, "OUTSIDE_SECONDS", -1.0)
    _desktop_waits(tmp_path, monkeypatch)
    running = ["sub:cli:t1: researching"]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    restart.set_subagent_wait(
        lambda: "\n".join(running),
        600,
        answering=lambda: False,
        updating=_no_update,
        ready=_ready,
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    await move.tick()
    assert restart.waiting()
    (tmp_path / WAITING).unlink()  # the owner closes the desktop
    await move.tick()
    assert not restart.waiting() and not restart.holds_spawns()
    running.clear()
    await asyncio.sleep(0.3)
    assert restarts == []
    (tmp_path / WAITING).touch()  # the desktop opens again
    await move.tick()
    assert restarts == [True]


async def test_a_closed_desktop_ends_a_handover_wait_before_it_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    running = ["sub:cli:t1: researching"]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    restart.set_subagent_wait(
        lambda: "\n".join(running),
        600,
        answering=lambda: False,
        updating=_no_update,
        ready=_ready,
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    await move.tick()
    assert restart.waiting()
    (tmp_path / WAITING).unlink()  # closed, but no tick comes before the subagents end
    running.clear()
    await asyncio.sleep(0.3)
    assert restarts == [] and not restart.holds_spawns()


async def test_a_restart_that_joins_a_handover_wait_keeps_it_when_the_desktop_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _desktop_waits(tmp_path, monkeypatch)
    running = ["sub:cli:t1: researching"]
    restarts: list[bool] = []
    restart = RestartController(lambda: restarts.append(True), instance_dir=tmp_path)
    restart.set_subagent_wait(
        lambda: "\n".join(running),
        600,
        answering=lambda: False,
        updating=_no_update,
        ready=_ready,
    )
    move = GiveWay(restart, InflightLog(tmp_path), tmp_path, _no_update)
    await move.tick()
    assert restart.request(RestartNotice("cli", "cli:t", "reload")) != ""  # joins
    (tmp_path / WAITING).unlink()
    await move.tick()
    assert restart.waiting()
    running.clear()
    await asyncio.sleep(0.3)
    assert restarts == [True]
