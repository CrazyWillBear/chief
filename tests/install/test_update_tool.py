"""The ``update`` tool, against real git: switch to a tag and ask for a restart."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from chief.config import Config
from chief.install import update_guard
from chief.install.update_tool import register_update_tool
from chief.provider.base import ToolCall
from chief.restart.controller import RestartController
from chief.restart.notice import RestartNotice, take_restart_notice
from chief.tools import ToolContext, ToolRegistry
from tests.install.test_update import SyncSpy, _head, _release, box, upstream

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests


CHAT = ToolContext(thread_key="web:1", channel="web")


class Update:
    """The tool on a real box and restart controller, with scripted subagents."""

    def __init__(self, box: Path, upstream: Path, limit: float = 600.0) -> None:
        self.box = box
        self.subagents = ""
        self.fired: list[bool] = []
        self.told: list[tuple[str, str, bool]] = []
        self.sync: Callable[[Path], str | None] = SyncSpy()
        self.config_error = ""
        self.source = str(upstream)
        self.restart = RestartController(
            lambda: self.fired.append(True), instance_dir=box.parent
        )
        self.restart.set_subagent_wait(
            lambda: self.subagents,
            limit,
            answering=lambda: False,
            updating=lambda: update_guard.switching(box),
            ready=self._ready,
        )
        self._registry = ToolRegistry()
        register_update_tool(
            self._registry,
            repo_dir=box,
            restart=self.restart,
            tell=self._tell,
            load=self._load,
            sync=lambda repo: self.sync(repo),
        )

    async def _ready(self, asked: bool) -> bool:
        return not self.config_error

    async def _tell(self, context: ToolContext, text: str, wake: bool) -> None:
        self.told.append((context.thread_key, text, wake))

    def _load(self) -> Config:
        if self.config_error:
            raise ValueError(self.config_error)
        return Config(update_source=self.source, packages_repo="")

    async def call(self, context: ToolContext = CHAT, **arguments: object) -> str:
        return await self._registry.dispatch(
            ToolCall(id="1", name="update", arguments=arguments), context
        )

    async def until(self, predicate: Callable[[], bool]) -> None:
        async with asyncio.timeout(10):
            while not predicate():
                await asyncio.sleep(0.01)


@pytest.fixture
def update(box: Path, upstream: Path) -> Update:
    return Update(box, upstream)


@pytest.fixture
def release(upstream: Path) -> str:
    return _release(upstream, "0.4.0", upstream / "README.md", "four\n")


async def test_update_tool_switches_and_requests_a_restart(
    update: Update, box: Path, release: str
) -> None:
    result = await update.call()
    assert _head(box) == release
    assert "updated to v0.4.0" in result
    assert result.endswith("restarting into it after this turn")
    pending = update_guard.read_pending(update_guard.marker_path(box))
    assert pending is not None and pending.target_commit == release
    assert update.told == []  # the answer is the report
    await update.restart.fire_if_requested()
    assert update.fired == [True]
    notice = take_restart_notice(box.parent)
    assert notice == RestartNotice("web", "web:1", "update to v0.4.0")


async def test_an_update_waits_for_subagents_before_anything_moves(
    update: Update, box: Path, release: str
) -> None:
    before = _head(box)
    update.subagents = "sub:web:1: busy"
    result = await update.call()
    assert "v0.4.0 is out" in result
    assert "once these subagents finish, or 10 minutes" in result
    assert "sub:web:1: busy" in result
    assert update.restart.holds_spawns() and not update.restart.requested()
    await asyncio.sleep(0.3)
    assert _head(box) == before
    assert not update_guard.marker_path(box).exists()
    assert update.told == []

    update.subagents = ""
    await update.until(lambda: update.fired == [True])
    assert _head(box) == release
    [(chat, text, wake)] = update.told
    # The restart comes right after, so the next boot wakes the chat.
    assert chat == "web:1" and "updated to v0.4.0" in text and not wake
    notice = take_restart_notice(box.parent)
    assert notice == RestartNotice("web", "web:1", "update to v0.4.0")


async def test_an_update_goes_in_at_the_limit_and_the_restart_does_not_wait_again(
    box: Path, upstream: Path, release: str
) -> None:
    update = Update(box, upstream, limit=0.1)
    update.subagents = "sub:web:1: stuck"  # it never ends
    await update.call()
    await update.until(lambda: update.fired == [True])
    assert _head(box) == release


async def test_no_subagent_starts_during_an_update_that_need_not_wait(
    update: Update, release: str
) -> None:
    held: list[bool] = []

    def sync(repo: Path) -> str | None:
        held.append(update.restart.holds_spawns())
        update.subagents = "sub:web:1: got in all the same"
        return None

    update.sync = sync
    await update.call()
    assert held == [True]
    assert update.restart.requested()  # no wait on top of the new files


@pytest.mark.parametrize("now", [False, True])
async def test_with_no_newer_release_nothing_waits(update: Update, now: bool) -> None:
    update.subagents = "sub:web:1: busy"
    assert "already up to date" in await update.call(now=now)
    assert not update.restart.waiting() and not update.restart.holds_spawns()
    assert not update_guard.marker_path(update.box).exists()


async def test_packages_only_never_waits(update: Update, release: str) -> None:
    before = _head(update.box)
    update.subagents = "sub:web:1: busy"
    result = await update.call(packages_only=True)
    assert "is out" not in result
    assert not update.restart.holds_spawns()
    assert _head(update.box) == before


async def test_a_second_update_joins_the_wait_and_now_ends_it(
    update: Update, release: str
) -> None:
    update.subagents = "sub:web:1: busy"
    await update.call()
    other = ToolContext(thread_key="web:2", channel="web")
    assert "once these subagents finish" in await update.call(other)
    assert "right away" in await update.call(other, now=True)
    await update.until(lambda: update.fired == [True])
    assert _head(update.box) == release
    assert [chat for chat, _, _ in update.told] == ["web:1"]


async def test_update_now_does_not_wait_for_a_running_subagent(
    update: Update, release: str
) -> None:
    update.subagents = "sub:web:1: busy"
    assert "updated to v0.4.0" in await update.call(now=True)
    assert update.restart.requested()


async def test_restart_now_puts_the_waiting_update_in_first(
    update: Update, release: str
) -> None:
    update.subagents = "sub:web:1: busy"
    await update.call()
    assert "installed first" in update.restart.request(now=True)
    await update.until(lambda: update.fired == [True])
    assert _head(update.box) == release


async def test_a_shutdown_during_the_wait_drops_the_update(
    update: Update, release: str
) -> None:
    before = _head(update.box)
    update.subagents = "sub:web:1: busy"
    await update.call()
    update.restart.close()
    update.subagents = ""
    await asyncio.sleep(0.3)
    update.subagents = "sub:web:1: busy"
    assert "it is stopping" in await update.call()
    await asyncio.sleep(0.1)
    assert _head(update.box) == before
    assert update.fired == [] and update.told == []
    assert not update_guard.marker_path(update.box).exists()


async def test_a_config_that_broke_during_the_wait_moves_nothing(
    update: Update, release: str
) -> None:
    before = _head(update.box)
    update.subagents = "sub:web:1: busy"
    await update.call()
    update.config_error = "quiet hours are nonsense"
    update.subagents = ""
    await update.until(lambda: not update.restart.waiting())
    [(chat, text, wake)] = update.told
    assert chat == "web:1" and "quiet hours are nonsense" in text
    assert wake  # nothing restarts, so the chat hears it now
    assert _head(update.box) == before and update.fired == []
    assert not update.restart.holds_spawns()


async def test_a_sync_that_blows_up_after_the_wait_is_reported(
    update: Update, release: str
) -> None:
    def sync(repo: Path) -> str | None:
        raise ZeroDivisionError("boom")

    update.sync = sync
    update.subagents = "sub:web:1: busy"
    await update.call()
    update.subagents = ""
    await update.until(lambda: not update.restart.waiting())
    [(_, text, wake)] = update.told
    assert "ZeroDivisionError: boom" in text and wake
    assert update.fired == []


async def test_chief_does_not_move_in_the_middle_of_its_own_update(
    update: Update, release: str
) -> None:
    """Its restart left the new release without all its dependencies."""
    update.restart.request(can_wait=True)
    during: list[bool] = []

    def sync(repo: Path) -> str | None:
        during.append(update.restart.requested())
        return None

    update.sync = sync
    await update.call()
    assert during == [False]
    assert update.restart.requested()  # its own, into the new release


async def test_update_tool_up_to_date_requests_no_restart(update: Update) -> None:
    result = await update.call()
    assert "already up to date" in result
    assert not update.restart.requested()
    assert not update_guard.marker_path(update.box).exists()


async def test_update_tool_reports_a_bad_config_and_moves_nothing(
    update: Update, release: str
) -> None:
    update.config_error = "update.source is nonsense"
    before = _head(update.box)
    result = await update.call()
    assert result.startswith("error: ") and "nonsense" in result
    assert _head(update.box) == before and not update.restart.requested()


async def test_update_tool_refuses_a_config_chief_could_not_start_from(
    box: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default source read runs the start check, so a bad alias moves nothing."""
    instance = tmp_path / "instance"
    instance.mkdir()
    (instance / "config.yaml").write_text(
        "provider_aliases:\n  opus: {backend: typo, model: m}\n"
    )
    monkeypatch.chdir(instance)
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    registry = ToolRegistry()
    restart = RestartController(lambda: None)

    async def tell(context: ToolContext, text: str, wake: bool) -> None:
        raise AssertionError("nothing waited")

    register_update_tool(
        registry, repo_dir=box, restart=restart, tell=tell, sync=SyncSpy()
    )
    before = _head(box)
    result = await registry.dispatch(ToolCall(id="1", name="update", arguments={}))
    assert result.startswith("error: ")
    assert "provider_aliases.opus.backend" in result
    assert _head(box) == before and not restart.requested()
