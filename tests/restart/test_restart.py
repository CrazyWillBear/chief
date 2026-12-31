"""The plain restart: drain turns, exec, report back on the requesting thread."""

import asyncio
import json
import threading
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import pytest

from chief.agent.restart_gate import RestartAfter
from chief.audit import AuditLog
from chief.config import ConfigError
from chief.persistence.private_files import RESTART_NOTICE
from chief.provider.base import ToolCall
from chief.restart.controller import RestartController, restart_daemon
from chief.restart.notice import (
    NOTICE_TTL_SECONDS,
    RestartNotice,
    take_restart_notice,
    write_restart_notice,
)
from chief.restart.tool import register_restart_tool
from chief.tools import ToolContext, ToolRegistry


class RestartSpy:
    """Stands in for RestartController.request (which takes the notice)."""

    def __init__(self, waits: str = "") -> None:
        self.called = False
        self.notice: RestartNotice | None = None
        self.now = False
        self.waits = waits

    def __call__(
        self, notice: RestartNotice | None = None, *, now: bool = False
    ) -> str:
        self.called = True
        self.notice = notice
        self.now = now
        return self.waits


# --- the restart tool -------------------------------------------------------


async def test_restart_tool_requests_a_restart_for_the_calling_thread(
    tmp_path: Path,
) -> None:
    registry, spy = ToolRegistry(), RestartSpy()
    audit = AuditLog(tmp_path / "audit.jsonl")
    register_restart_tool(registry, spy, audit, validate_config=lambda: None)
    result = await registry.dispatch(
        ToolCall(id="1", name="restart", arguments={"reason": "load config"}),
        ToolContext(thread_key="web:main", channel="web"),
    )
    assert result.startswith("restarting")
    assert spy.notice == RestartNotice("web", "web:main", "load config")
    entries = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert [e["kind"] for e in entries] == ["restart"]


async def test_restart_tool_says_what_a_restart_waits_for(tmp_path: Path) -> None:
    waits = (
        "once these subagents finish, or 10 minutes after the first request"
        " at most:\nsub:web:main:1: busy"
    )
    registry, spy = ToolRegistry(), RestartSpy(waits)
    register_restart_tool(
        registry, spy, AuditLog(tmp_path / "audit.jsonl"), validate_config=lambda: None
    )
    result = await registry.dispatch(
        ToolCall(id="1", name="restart", arguments={"now": True}),
        ToolContext(thread_key="web:main", channel="web"),
    )
    assert spy.now is True
    assert result.startswith("restart waiting: it goes ahead once these subagents")
    assert "sub:web:main:1: busy" in result
    assert "No new subagents start until then" in result


async def test_restart_tool_refuses_when_the_live_config_fails_to_load(
    tmp_path: Path,
) -> None:
    # A bad config.yaml would crash-loop the boot, and nothing rolls it back.
    def bad_config() -> object:
        raise ConfigError("owner_handles must be a quoted handle")

    registry, spy = ToolRegistry(), RestartSpy()
    audit = AuditLog(tmp_path / "audit.jsonl")
    register_restart_tool(registry, spy, audit, validate_config=bad_config)
    result = await registry.dispatch(
        ToolCall(id="1", name="restart", arguments={}),
        ToolContext(thread_key="web:main", channel="web"),
    )
    assert result.startswith("error: config.yaml")
    assert "quoted handle" in result
    assert not spy.called


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The instance dir, where the default check reads config.yaml."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CHIEF_STARTCHECK_TEST_KEY", raising=False)
    return tmp_path


@pytest.mark.parametrize(
    ("config_text", "key"),
    [
        (
            "provider_aliases:\n  opus: {backend: typo, model: m}\n",
            "provider_aliases.opus.backend",
        ),
        ("quiet_hours: nonsense\n", "quiet_hours"),
    ],
)
async def test_restart_refuses_a_config_chief_could_not_start_from(
    instance: Path, config_text: str, key: str
) -> None:
    (instance / "config.yaml").write_text(config_text)
    registry, spy = ToolRegistry(), RestartSpy()
    register_restart_tool(registry, spy, AuditLog(instance / "audit.jsonl"))
    result = await registry.dispatch(
        ToolCall(id="1", name="restart", arguments={}),
        ToolContext(thread_key="web:main", channel="web"),
    )
    assert result.startswith("error: config.yaml is invalid; not restarted")
    assert key in result
    assert not spy.called


async def test_restart_restarts_a_config_whose_model_key_is_unset(
    instance: Path,
) -> None:
    """A backend that is not the default may lack its key; chief starts anyway."""
    (instance / "config.yaml").write_text(
        "provider_backends:\n"
        "  proxy: {base_url: 'http://127.0.0.1:8000/v1', "
        "api_key_env: CHIEF_STARTCHECK_TEST_KEY}\n"
        "provider_aliases:\n  opus: {backend: proxy, model: m}\n"
    )
    registry, spy = ToolRegistry(), RestartSpy()
    register_restart_tool(registry, spy, AuditLog(instance / "audit.jsonl"))
    result = await registry.dispatch(
        ToolCall(id="1", name="restart", arguments={}),
        ToolContext(thread_key="web:main", channel="web"),
    )
    assert result.startswith("restarting")
    assert spy.called


# --- restart notice and controller ------------------------------------------


async def test_controller_writes_the_notice_only_at_reboot_time(
    tmp_path: Path,
) -> None:
    """The disk write and the re-exec must be adjacent, not a drain apart."""
    at_reboot: list[bool] = []
    controller = RestartController(
        lambda: at_reboot.append((tmp_path / RESTART_NOTICE).exists()),
        notice_dir=tmp_path,
    )
    controller.request(RestartNotice("cli", "cli:t", "reload"))
    # Requested, turn still running: nothing on disk for a stray reboot yet.
    assert not (tmp_path / RESTART_NOTICE).exists()
    await controller.fire_if_requested()
    assert at_reboot == [True]
    notice = take_restart_notice(tmp_path)
    assert notice is not None
    assert notice.thread_key == "cli:t"
    assert notice.text() == "✅ restart success — back up (reload)"


async def test_controller_without_a_notice_writes_nothing(tmp_path: Path) -> None:
    controller = RestartController(lambda: None, notice_dir=tmp_path)
    controller.request()
    await controller.fire_if_requested()
    assert take_restart_notice(tmp_path) is None


@pytest.mark.parametrize("age", [NOTICE_TTL_SECONDS + 1, -60, float("nan")])
def test_stale_notice_is_dropped_unread(tmp_path: Path, age: float) -> None:
    """A reboot that never happened must not congratulate a later one."""
    write_restart_notice(tmp_path, RestartNotice("imessage", "+1555", "old news"))
    path = tmp_path / RESTART_NOTICE
    data = json.loads(path.read_text())
    data["written_at"] = time.time() - age
    path.write_text(json.dumps(data))
    assert take_restart_notice(tmp_path) is None
    # Dropped, not left to be claimed by the boot after this one either.
    assert not path.exists()


def test_fresh_notice_survives_the_ttl_check(tmp_path: Path) -> None:
    write_restart_notice(tmp_path, RestartNotice("cli", "cli:t", "just now"))
    assert take_restart_notice(tmp_path) is not None


def test_unreadable_notice_is_consumed_not_raised(tmp_path: Path) -> None:
    path = tmp_path / RESTART_NOTICE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    assert take_restart_notice(tmp_path) is None
    assert not path.exists()


async def test_a_handover_does_not_cost_a_thread_its_restart_report(
    tmp_path: Path,
) -> None:
    """The desktop may open while the turn that asked for a restart still runs."""
    controller = RestartController(lambda: None, notice_dir=tmp_path)
    controller.request(RestartNotice("web", "web:main", "update"))
    controller.request()
    await controller.fire_if_requested()
    notice = take_restart_notice(tmp_path)
    assert notice is not None and notice.reason == "update"


async def test_restart_controller_drains_active_turns_before_firing() -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    await controller.enter_turn()
    controller.request()
    fire = asyncio.create_task(controller.fire_if_requested())
    await asyncio.sleep(0.01)
    assert not fired
    controller.leave_turn()
    await asyncio.wait_for(fire, 1)
    assert fired == [True]


async def test_a_restart_waits_for_work_outside_a_turn() -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    with controller.outside_turn():
        controller.request()
        firing = asyncio.create_task(controller.fire_if_requested())
        await asyncio.sleep(0.05)
        assert not fired
    await asyncio.wait_for(firing, 1)
    assert fired == [True]


@pytest.mark.parametrize("asked_by", ["the turn", "the card's call"])
async def test_a_closing_card_fires_only_the_restart_its_own_call_asked_for(
    asked_by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = asyncio.Event()
    controller = RestartController(fired.set)
    soon = partial(controller.fire_once_answered, within=0.05)
    monkeypatch.setattr(controller, "fire_once_answered", soon)
    await controller.enter_turn()
    if asked_by == "the turn":
        controller.request()
    with controller.closing_card():
        if asked_by == "the card's call":
            controller.request()
    if asked_by == "the turn":
        await asyncio.sleep(0.3)  # past the wait, after which the turn is cut off
        assert not fired.is_set()
        controller.leave_turn()
        await controller.fire_if_requested()
    await asyncio.wait_for(fired.wait(), 1)


async def test_restart_controller_fires_once_for_turns_that_end_together() -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    await controller.enter_turn()
    controller.request()
    fires = [asyncio.create_task(controller.fire_if_requested()) for _ in range(2)]
    await asyncio.sleep(0)  # both are draining
    controller.leave_turn()
    await asyncio.wait_for(asyncio.gather(*fires), 1)
    assert fired == [True]


def logged_errors(caplog: pytest.LogCaptureFixture) -> list[BaseException | None]:
    """The exception of every record logged with one, in order."""
    return [r.exc_info[1] for r in caplog.records if r.exc_info]


async def end_turn(
    controller: RestartController, ending: asyncio.Event, error: Exception | None = None
) -> None:
    """End a turn; once ``ending`` is seen set, it is waiting on the drain."""
    async with RestartAfter(controller):
        ending.set()
        if error is not None:
            raise error


async def test_a_failed_turn_is_logged_when_another_turn_fires_the_restart(
    caplog: pytest.LogCaptureFixture,
) -> None:
    errors_at_exec: list[list[BaseException | None]] = []
    controller = RestartController(lambda: errors_at_exec.append(logged_errors(caplog)))
    await controller.enter_turn()  # a slow turn, which both others wait for
    controller.request()
    ending, failing = asyncio.Event(), asyncio.Event()
    error = RuntimeError("send failed")
    fires = asyncio.create_task(end_turn(controller, ending))
    await asyncio.wait_for(ending.wait(), 1)
    fails = asyncio.create_task(end_turn(controller, failing, error))
    await asyncio.wait_for(failing.wait(), 1)

    controller.leave_turn()
    await asyncio.wait_for(fires, 1)
    with pytest.raises(RuntimeError, match="send failed"):
        await asyncio.wait_for(fails, 1)

    assert errors_at_exec == [[error]]
    assert logged_errors(caplog) == [error]


async def test_a_failed_turn_cancelled_while_draining_is_logged_and_fires_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    await controller.enter_turn()
    controller.request()
    failing = asyncio.Event()
    error = RuntimeError("send failed")
    fails = asyncio.create_task(end_turn(controller, failing, error))
    await asyncio.wait_for(failing.wait(), 1)
    logged_before_cancel = logged_errors(caplog)

    fails.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fails

    assert logged_before_cancel == [error]
    assert logged_errors(caplog) == [error]
    assert fired == []


async def test_restart_controller_admits_turns_again_when_the_exec_fails() -> None:
    def failing_exec() -> None:
        raise OSError("exec failed")

    controller = RestartController(failing_exec)
    controller.request()
    with pytest.raises(OSError, match="exec failed"):
        await controller.fire_if_requested()
    await asyncio.wait_for(controller.enter_turn(), 1)


async def test_restart_controller_holds_new_turns_once_requested() -> None:
    controller = RestartController(lambda: None)
    controller.request()
    entering = asyncio.create_task(controller.enter_turn())
    await asyncio.sleep(0.01)
    assert not entering.done()
    entering.cancel()


async def test_restart_controller_times_out_a_stuck_turn() -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True), drain_timeout=0.02)
    await controller.enter_turn()
    controller.request()
    await asyncio.wait_for(controller.fire_if_requested(), 1)
    assert fired == [True]


async def test_restart_controller_noop_without_request() -> None:
    fired: list[bool] = []
    controller = RestartController(lambda: fired.append(True))
    await controller.fire_if_requested()
    assert fired == []


async def test_a_command_puts_off_only_a_restart_that_can_wait(
    tmp_path: Path,
) -> None:
    restarts: list[bool] = []
    restart = RestartController(
        lambda: restarts.append(True), drain_timeout=0.05, notice_dir=tmp_path
    )
    restart.request(can_wait=True)
    with restart.outside_turn():
        assert not restart.requested()
    # One somebody asked for stays, whatever else is asked for after it.
    restart.request()
    restart.request(can_wait=True)
    with restart.outside_turn():
        assert restart.requested()
        await restart.fire_if_requested()
    assert restarts == [True]


async def test_a_turn_stops_waiting_for_a_restart_that_was_put_off(
    tmp_path: Path,
) -> None:
    """Its chat would take no message until the command is over."""
    restart = RestartController(lambda: None, notice_dir=tmp_path)
    await restart.enter_turn()
    restart.request(can_wait=True)
    over = asyncio.create_task(restart.fire_if_requested())
    await asyncio.sleep(0)
    with restart.outside_turn():
        await asyncio.wait_for(over, 1)


# --- ending the child processes ---------------------------------------------


async def test_children_end_after_the_turns_and_work_begun_then_is_waited_for(
    tmp_path: Path,
) -> None:
    order: list[str] = []
    ending, ended, over = asyncio.Event(), asyncio.Event(), asyncio.Event()
    restart = RestartController(lambda: order.append("exec"), notice_dir=tmp_path)

    async def close() -> None:
        order.append("close")
        ending.set()
        await ended.wait()

    async def command() -> None:
        with restart.outside_turn():
            await over.wait()
            order.append("command")

    restart.add_closer(close)
    await restart.enter_turn()
    restart.request(can_wait=True)
    fires = [asyncio.create_task(restart.fire_if_requested()) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert order == []
    restart.leave_turn()
    await asyncio.wait_for(ending.wait(), 1)
    running = asyncio.create_task(command())  # too late to take the restart back
    await asyncio.sleep(0)
    ended.set()
    await asyncio.sleep(0.01)
    over.set()
    await asyncio.wait_for(asyncio.gather(running, *fires), 1)
    assert order == ["close", "command", "exec"]


async def test_children_that_do_not_end_never_stop_a_restart(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("chief.restart.controller.CLOSE_TIMEOUT_SECONDS", 0.02)
    order: list[str] = []
    restart = RestartController(lambda: order.append("exec"))

    async def fails() -> None:
        raise RuntimeError("no such process")

    async def hangs() -> None:
        await asyncio.Event().wait()

    async def works() -> None:
        order.append("close")

    for close in (fails, hangs, works):
        restart.add_closer(close)
    restart.request()
    await asyncio.wait_for(restart.fire_if_requested(), 1)
    assert order == ["close", "exec"]
    assert len(logged_errors(caplog)) == 2


async def test_a_shutdown_while_children_end_drops_the_restart() -> None:
    fired: list[bool] = []
    restart = RestartController(lambda: fired.append(True))

    async def shutdown() -> None:
        restart.close()

    restart.add_closer(shutdown)
    restart.request()
    await restart.fire_if_requested()
    assert fired == []


# --- waiting for running subagents ------------------------------------------


class Running:
    """Stands in for the pool's listing: empty once no subagent runs."""

    def __init__(self, text: str = "") -> None:
        self.text = text

    def __call__(self) -> str:
        return self.text


async def always_ready(asked: bool) -> bool:
    return True


async def broken(asked: bool) -> bool:
    return False


async def until(predicate: Callable[[], bool]) -> None:
    async def loop() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(loop(), timeout=5)


def waiting_on(
    controller: RestartController,
    running: Running,
    limit: float = 600.0,
    *,
    updating: Callable[[], bool] = lambda: False,
    ready: Callable[[bool], Awaitable[bool]] = always_ready,
) -> RestartController:
    controller.set_subagent_wait(
        running, limit, answering=lambda: False, updating=updating, ready=ready
    )
    return controller


async def test_a_restart_waits_for_running_subagents_and_admits_turns(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: researching")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )
    notice = controller.request(RestartNotice("cli", "cli:t", "reload"))
    assert "once these subagents finish" in notice
    assert "sub:cli:t1: researching" in notice
    assert not controller.requested()
    assert controller.holds_spawns()
    await asyncio.wait_for(controller.enter_turn(), 1)  # turns still admitted
    controller.leave_turn()
    await asyncio.sleep(0.2)
    assert fired == []
    running.text = ""
    await until(lambda: fired == [True])
    assert not controller.holds_spawns()


async def test_a_wait_gives_up_after_its_limit(tmp_path: Path) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: stuck")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        running,
        limit=0.05,
    )
    assert controller.request() != ""
    await until(lambda: fired == [True])


async def test_a_second_request_joins_the_wait(tmp_path: Path) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: slow")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        running,
        limit=0.5,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    first = controller.request(RestartNotice("cli", "cli:a", "first"))
    await asyncio.sleep(0.4)
    second = controller.request(RestartNotice("web", "web:b", "second"))
    assert second == first
    await until(lambda: fired == [True])
    # Its own 0.5 s from the first request, not from the second's 0.4 s.
    assert loop.time() - started < 0.75
    notice = take_restart_notice(tmp_path)
    assert notice is not None and notice.reason == "first"


async def test_now_ends_the_wait_and_the_restart_fires_at_the_next_boundary(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        Running("sub:cli:t1: busy"),
    )
    controller.request()
    assert controller.request(now=True) == ""
    assert controller.requested()
    await asyncio.sleep(0.2)
    assert fired == []  # no turn ends in this test: the boundary is the call below
    await controller.fire_if_requested()
    assert fired == [True]


async def test_close_during_the_wait_means_no_restart(tmp_path: Path) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )
    controller.request()
    controller.close()
    running.text = ""
    await asyncio.sleep(0.3)
    assert controller.request() == ""
    await controller.fire_if_requested()
    assert fired == []
    assert not controller.requested()
    assert not controller.holds_spawns()


async def test_the_exec_is_held_while_an_update_moves_the_code(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    updating = [True]
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        running,
        updating=lambda: updating[0],
    )
    controller.request()
    running.text = ""
    await asyncio.sleep(0.3)
    assert fired == [] and not controller.requested()
    updating[0] = False
    await until(lambda: fired == [True])


async def test_a_failing_config_check_abandons_the_restart(tmp_path: Path) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        running,
        ready=broken,
    )
    controller.request(RestartNotice("cli", "cli:t", "reload"))
    running.text = ""
    await until(lambda: not controller.waiting())
    assert fired == [] and not controller.requested()
    assert not controller.holds_spawns()
    # The abandoned notice must not be reported by a later restart.
    controller.request()
    await controller.fire_if_requested()
    assert fired == [True]
    assert take_restart_notice(tmp_path) is None


async def test_a_handover_wait_checks_the_config_before_it_moves(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        running,
        ready=broken,
    )
    assert controller.request(can_wait=True) != ""
    running.text = ""
    await until(lambda: not controller.waiting())
    assert fired == [] and not controller.requested()
    assert not controller.holds_spawns()


@pytest.mark.parametrize(("listing", "limit"), [("sub:cli:t1: busy", 0.0), ("", 600.0)])
async def test_no_limit_or_no_subagents_restarts_as_before(
    tmp_path: Path, listing: str, limit: float
) -> None:
    fired: list[bool] = []
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        Running(listing),
        limit=limit,
    )
    assert controller.request() == ""
    assert controller.requested()
    await controller.fire_if_requested()
    assert fired == [True]


async def test_a_wait_that_ends_during_outside_work_is_dropped(tmp_path: Path) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )
    assert controller.request(can_wait=True) != ""
    with controller.outside_turn():
        running.text = ""
        await asyncio.sleep(0.3)
        assert not controller.waiting()
    await asyncio.sleep(0.2)
    assert fired == [] and not controller.requested()


async def test_a_wait_for_a_handover_is_dropped_once_it_is_no_longer_wanted(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    wanted = [True]
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )
    assert controller.request(wanted=lambda: wanted[0]) != ""
    wanted[0] = False  # the desktop closed while the subagents run
    running.text = ""
    await until(lambda: not controller.waiting())
    assert fired == [] and not controller.requested()
    assert not controller.holds_spawns()


async def test_a_restart_that_joins_a_handover_wait_is_not_dropped_by_its_check(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    checking = threading.Event()
    release = threading.Event()

    def wanted() -> bool:
        checking.set()
        release.wait(5)
        return False

    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        Running("sub:cli:t1: busy"),
        limit=0.05,
    )
    controller.request(wanted=wanted)
    await until(checking.is_set)
    controller.request(RestartNotice("cli", "cli:t", "reload"))  # joins while checked
    release.set()
    await until(lambda: fired == [True])


async def test_an_update_that_joins_a_handover_wait_outlives_its_desktop(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    installed: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )

    async def install() -> bool:
        installed.append(True)
        return False  # refused: nothing moved

    controller.request(can_wait=True, wanted=lambda: False)
    assert "sub:cli:t1" in controller.wait_to_update(install)
    controller.withdraw()  # the desktop closed
    assert controller.waiting()
    running.text = ""
    await until(lambda: not controller.waiting())
    # The handover asks again by itself if the desktop is still open.
    assert installed == [True] and fired == []


@pytest.mark.parametrize("restart_first", [False, True])
async def test_a_restart_that_waits_with_a_refused_update_still_happens(
    tmp_path: Path, restart_first: bool
) -> None:
    fired: list[bool] = []
    running = Running("sub:cli:t1: busy")
    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path), running
    )

    async def refused() -> bool:
        return False

    asks: list[Callable[[], str]] = [
        lambda: controller.request(RestartNotice("cli", "cli:t", "reload")),
        lambda: controller.wait_to_update(refused),
    ]
    for ask in asks if restart_first else reversed(asks):
        assert "sub:cli:t1" in ask()
    running.text = ""
    await until(lambda: fired == [True])
    notice = take_restart_notice(tmp_path)
    assert notice is not None and notice.reason == "reload"


async def test_an_update_that_joins_during_the_last_checks_is_installed(
    tmp_path: Path,
) -> None:
    fired: list[bool] = []
    installed: list[bool] = []
    checking, release = asyncio.Event(), asyncio.Event()

    async def ready(asked: bool) -> bool:
        checking.set()
        await release.wait()
        return True

    async def install() -> bool:
        installed.append(True)
        return True

    controller = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        Running("sub:cli:t1: busy"),
        limit=0.05,
        ready=ready,
    )
    controller.request()
    await asyncio.wait_for(checking.wait(), 5)
    assert controller.wait_to_update(install) != ""
    release.set()
    await until(lambda: fired == [True])
    assert installed == [True]


@pytest.mark.parametrize("now", [False, True])
async def test_a_restart_asked_again_during_an_update_still_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: bool
) -> None:
    monkeypatch.setattr("chief.restart.controller.UPDATE_POLL_SECONDS", 0.01)
    fired: list[bool] = []
    updating = [True]
    running = Running("sub:cli:t1: busy")
    restart = waiting_on(
        RestartController(
            lambda: fired.append(True), drain_timeout=0.05, notice_dir=tmp_path
        ),
        running,
        updating=lambda: updating[0],
    )
    restart.request()
    running.text = ""  # the subagents are gone; the update still holds the restart
    await asyncio.sleep(0.3)
    restart.request(now=now)  # ends the wait, but not the hold for the update
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(restart.fire_if_requested(), 0.2)
    assert fired == []
    updating[0] = False
    await asyncio.wait_for(restart.fire_if_requested(), 1)
    assert fired == [True]


async def test_closing_during_an_update_hold_means_no_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.restart.controller.UPDATE_POLL_SECONDS", 0.01)
    fired: list[bool] = []
    restart = waiting_on(
        RestartController(lambda: fired.append(True), notice_dir=tmp_path),
        Running(""),
        updating=lambda: True,
    )
    restart.request()
    fire = asyncio.create_task(restart.fire_if_requested())
    await asyncio.sleep(0.1)
    restart.close()
    await asyncio.wait_for(fire, 1)
    assert fired == []


async def test_a_turn_still_running_after_an_update_commits_before_the_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.restart.controller.UPDATE_POLL_SECONDS", 0.01)
    fired: list[bool] = []
    updating = [True]
    restart = waiting_on(
        RestartController(
            lambda: fired.append(True), drain_timeout=0.5, notice_dir=tmp_path
        ),
        Running(""),
        updating=lambda: updating[0],
    )
    await restart.enter_turn()
    restart.request()
    fire = asyncio.create_task(restart.fire_if_requested())
    await asyncio.sleep(0.7)  # the drain gives up on the turn; the update holds
    assert fired == []
    updating[0] = False
    await asyncio.sleep(0.2)  # the update is over, but the turn is still running
    assert fired == []
    restart.leave_turn()
    await asyncio.wait_for(fire, 2)
    assert fired == [True]


async def test_an_update_that_starts_while_turns_end_holds_the_exec_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("chief.restart.controller.UPDATE_POLL_SECONDS", 0.01)
    fired: list[bool] = []
    updating = [True]
    restart = waiting_on(
        RestartController(
            lambda: fired.append(True), drain_timeout=0.5, notice_dir=tmp_path
        ),
        Running(""),
        updating=lambda: updating[0],
    )
    await restart.enter_turn()
    restart.request()
    fire = asyncio.create_task(restart.fire_if_requested(drain=0))
    await asyncio.sleep(0.1)  # the update holds the exec
    updating[0] = False
    await asyncio.sleep(0.1)  # the update is over; the drain after it waits on the turn
    updating[0] = True  # another update starts while that turn ends
    restart.leave_turn()
    await asyncio.sleep(0.2)
    assert fired == []
    updating[0] = False
    await asyncio.wait_for(fire, 2)
    assert fired == [True]


async def test_the_update_probe_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The probe spawns git, so on the loop it would stall every chat.
    monkeypatch.setattr("chief.restart.controller.UPDATE_POLL_SECONDS", 0.01)
    on_loop: list[bool] = []
    updating = [True]

    def probe() -> bool:
        on_loop.append(threading.current_thread() is threading.main_thread())
        return updating[0]

    restart = waiting_on(
        RestartController(lambda: None, notice_dir=tmp_path),
        Running(""),
        updating=probe,
    )
    restart.request()
    fire = asyncio.create_task(restart.fire_if_requested())
    await until(lambda: len(on_loop) >= 3)
    updating[0] = False
    await asyncio.wait_for(fire, 1)
    assert not any(on_loop)


def test_a_real_exec_fails_its_test_instead_of_replacing_the_run() -> None:
    with pytest.raises(pytest.fail.Exception, match="exec"):
        restart_daemon()
