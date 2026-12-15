"""``/rollback`` and the ``rollback`` tool, on a real repo."""

from pathlib import Path

from chief.adapters.base import Message
from chief.instance_git import InstanceHistory
from chief.instance_tools import register_rollback_tool, rollback_command
from chief.provider.base import ToolCall
from chief.tools import ToolRegistry


async def two_turns(root: Path) -> tuple[InstanceHistory, str]:
    history = InstanceHistory(root)
    await history.ensure()
    (root / "a b.md").write_text("v1")
    await history.commit_turn("t1", "one")
    (root / "a b.md").write_text("v2")
    (root / "other.md").write_text("o")
    sha = await history.commit_turn("t1", "two")
    assert sha
    return history, sha


async def test_command_lists_then_restores_a_file_then_all(tmp_path: Path) -> None:
    history, sha = await two_turns(tmp_path)
    command = rollback_command(history)
    message = Message(channel="socket", thread_key="t1", sender="owner", text="")
    listing = await command("", message)
    assert listing.startswith(f"recent turns:\n{sha} t1: two")
    # The path is everything after the sha, spaces included.
    assert await command(f"{sha} a b.md", message) == (
        f"restored a b.md to before {sha}"
    )
    assert (tmp_path / "a b.md").read_text() == "v1"
    assert (tmp_path / "other.md").exists()
    assert "restored the instance" in await command(sha, message)
    assert not (tmp_path / "other.md").exists()


async def test_command_without_history(tmp_path: Path) -> None:
    command = rollback_command(InstanceHistory(tmp_path))
    message = Message(channel="socket", thread_key="t1", sender="owner", text="")
    assert await command("", message) == "no instance history"


async def test_tool_lists_and_restores(tmp_path: Path) -> None:
    history, sha = await two_turns(tmp_path)
    registry = ToolRegistry()
    register_rollback_tool(registry, history)
    listed = await registry.dispatch(ToolCall(id="1", name="rollback", arguments={}))
    assert f"{sha} t1: two" in listed
    restored = await registry.dispatch(
        ToolCall(id="2", name="rollback", arguments={"turn": sha, "path": "other.md"})
    )
    assert restored == f"restored other.md to before {sha}"
    assert not (tmp_path / "other.md").exists()
