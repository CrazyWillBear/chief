"""The ``update`` tool, against real git: switch to a tag and ask for a restart."""

from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

import pytest

from chief.config import Config
from chief.install import update_guard
from chief.install.update_tool import register_update_tool
from chief.provider.base import ToolCall
from chief.restart.controller import RestartController
from chief.restart.notice import RestartNotice
from chief.tools import ToolContext, ToolRegistry
from tests.install.test_update import SyncSpy, _head, _release, box, upstream

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests


def _record(
    requests: list[RestartNotice | None],
) -> Callable[[RestartNotice | None], str]:
    """A restart request that notes each asked for, and waits for nothing."""

    def request(notice: RestartNotice | None) -> str:
        requests.append(notice)
        return ""

    return request


async def _call_update(
    box: Path, upstream: Path, requests: list[RestartNotice | None]
) -> str:
    registry = ToolRegistry()
    register_update_tool(
        registry,
        repo_dir=box,
        request=_record(requests),
        outside_turn=nullcontext,
        load=lambda: Config(update_source=str(upstream), packages_repo=""),
        sync=SyncSpy(),
    )
    return await registry.dispatch(
        ToolCall(id="1", name="update", arguments={}),
        ToolContext(thread_key="web:1", channel="web"),
    )


async def test_update_tool_says_what_its_restart_waits_for(
    box: Path, upstream: Path
) -> None:
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    waits = (
        "once these subagents finish, or 10 minutes after the first request"
        " at most:\nsub:web:1: busy"
    )
    registry = ToolRegistry()
    register_update_tool(
        registry,
        repo_dir=box,
        request=lambda notice: waits,
        outside_turn=nullcontext,
        load_source=lambda: str(upstream),
        sync=SyncSpy(),
    )
    result = await registry.dispatch(
        ToolCall(id="1", name="update", arguments={}),
        ToolContext(thread_key="web:1", channel="web"),
    )
    assert "restarting into it once these subagents finish" in result
    assert "sub:web:1: busy" in result
    assert "Tell the owner what it waits for" in result


async def test_update_tool_switches_and_requests_a_restart(
    box: Path, upstream: Path
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    requests: list[RestartNotice | None] = []
    result = await _call_update(box, upstream, requests)
    assert _head(box) == release
    assert requests == [RestartNotice("web", "web:1", "update to v0.4.0")]
    assert "updated to v0.4.0" in result and "restarting" in result
    pending = update_guard.read_pending(update_guard.marker_path(box))
    assert pending is not None and pending.target_commit == release


async def test_chief_does_not_move_in_the_middle_of_its_own_update(
    box: Path, upstream: Path
) -> None:
    """Its restart left the new release without all its dependencies."""
    _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    restart = RestartController(lambda: None, instance_dir=box)
    restart.request(can_wait=True)
    during: list[bool] = []

    def sync(repo: Path) -> str | None:
        during.append(restart.requested())
        return None

    registry = ToolRegistry()
    register_update_tool(
        registry,
        repo_dir=box,
        request=restart.request,
        outside_turn=restart.outside_turn,
        load=lambda: Config(update_source=str(upstream), packages_repo=""),
        sync=sync,
    )
    await registry.dispatch(ToolCall(id="1", name="update", arguments={}))
    assert during == [False]
    assert restart.requested()  # its own, into the new release


async def test_update_tool_up_to_date_requests_no_restart(
    box: Path, upstream: Path
) -> None:
    requests: list[RestartNotice | None] = []
    result = await _call_update(box, upstream, requests)
    assert "already up to date" in result
    assert requests == []
    assert not update_guard.marker_path(box).exists()


async def test_update_tool_reports_a_bad_config_and_moves_nothing(
    box: Path,
) -> None:
    def broken() -> Config:
        raise ValueError("update.source is nonsense")

    registry = ToolRegistry()
    requests: list[RestartNotice | None] = []
    register_update_tool(
        registry,
        repo_dir=box,
        request=_record(requests),
        outside_turn=nullcontext,
        load=broken,
    )
    before = _head(box)
    result = await registry.dispatch(ToolCall(id="1", name="update", arguments={}))
    assert result.startswith("error: ") and "nonsense" in result
    assert _head(box) == before and requests == []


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
    requests: list[RestartNotice | None] = []
    register_update_tool(
        registry,
        repo_dir=box,
        request=_record(requests),
        outside_turn=nullcontext,
        sync=SyncSpy(),
    )
    before = _head(box)
    result = await registry.dispatch(ToolCall(id="1", name="update", arguments={}))
    assert result.startswith("error: ")
    assert "provider_aliases.opus.backend" in result
    assert _head(box) == before and requests == []
