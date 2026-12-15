"""The ``update`` tool, against real git: switch to a tag and ask for a restart."""

from pathlib import Path

from chief.install import update_guard
from chief.install.update_tool import register_update_tool
from chief.provider.base import ToolCall
from chief.restart.notice import RestartNotice
from chief.tools import ToolContext, ToolRegistry
from tests.install.test_update import SyncSpy, _head, _release, box, upstream

__all__ = ["box", "upstream"]  # fixtures, borrowed from the update tests


async def _call_update(
    box: Path, upstream: Path, pending: Path, requests: list[RestartNotice | None]
) -> str:
    registry = ToolRegistry()
    register_update_tool(
        registry,
        repo_dir=box,
        pending_path=pending,
        request=requests.append,
        load_source=lambda: str(upstream),
        sync=SyncSpy(),
    )
    return await registry.dispatch(
        ToolCall(id="1", name="update", arguments={}),
        ToolContext(thread_key="web:1", channel="web"),
    )


async def test_update_tool_switches_and_requests_a_restart(
    box: Path, upstream: Path, tmp_path: Path
) -> None:
    release = _release(upstream, "0.4.0", upstream / "README.md", "four\n")
    requests: list[RestartNotice | None] = []
    result = await _call_update(box, upstream, tmp_path / "pending.json", requests)
    assert _head(box) == release
    assert requests == [RestartNotice("web", "web:1", "update to v0.4.0")]
    assert "updated to v0.4.0" in result and "restarting" in result
    pending = update_guard.read_pending(tmp_path / "pending.json")
    assert pending is not None and pending.target_commit == release


async def test_update_tool_up_to_date_requests_no_restart(
    box: Path, upstream: Path, tmp_path: Path
) -> None:
    requests: list[RestartNotice | None] = []
    result = await _call_update(box, upstream, tmp_path / "pending.json", requests)
    assert "already up to date" in result
    assert requests == []
    assert not (tmp_path / "pending.json").exists()


async def test_update_tool_reports_a_bad_config_and_moves_nothing(
    box: Path, tmp_path: Path
) -> None:
    def broken() -> str:
        raise ValueError("update.source is nonsense")

    registry = ToolRegistry()
    requests: list[RestartNotice | None] = []
    register_update_tool(
        registry,
        repo_dir=box,
        pending_path=tmp_path / "pending.json",
        request=requests.append,
        load_source=broken,
    )
    before = _head(box)
    result = await registry.dispatch(ToolCall(id="1", name="update", arguments={}))
    assert result.startswith("error: ") and "nonsense" in result
    assert _head(box) == before and requests == []
