"""``/rollback`` and the ``rollback`` tool, on a real repo."""

from pathlib import Path

from chief.adapters.base import Message
from chief.instance_git import InstanceHistory
from chief.instance_tools import register_rollback_tool, rollback_command
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry


async def everything(thread: str) -> bool:
    return True


async def own_only(thread: str) -> bool:
    return False


async def two_turns(root: Path) -> tuple[InstanceHistory, str]:
    history = InstanceHistory(root)
    await history.ensure()
    (root / "a b.md").write_text("v1")
    await history.commit_turn("t1")
    (root / "a b.md").write_text("v2")
    (root / "other.md").write_text("o")
    sha = await history.commit_turn("t1")
    assert sha
    return history, sha


async def test_command_lists_then_restores_a_file_then_all(tmp_path: Path) -> None:
    history, sha = await two_turns(tmp_path)
    command = rollback_command(history, everything)
    message = Message(channel="socket", thread_key="t1", sender="owner", text="")
    listing = await command("", message)
    assert listing.startswith(f"recent turns:\n{sha} t1: a b.md and 1 more")
    # The path is everything after the sha, spaces included.
    assert await command(f"{sha} a b.md", message) == (
        f"restored a b.md to before {sha}"
    )
    assert (tmp_path / "a b.md").read_text() == "v1"
    assert (tmp_path / "other.md").exists()
    assert "restored the instance" in await command(sha, message)
    assert not (tmp_path / "other.md").exists()


async def test_command_without_history(tmp_path: Path) -> None:
    command = rollback_command(InstanceHistory(tmp_path), everything)
    message = Message(channel="socket", thread_key="t1", sender="owner", text="")
    assert await command("", message) == "no instance history"


async def test_tool_lists_and_restores(tmp_path: Path) -> None:
    history, sha = await two_turns(tmp_path)
    registry = ToolRegistry()
    register_rollback_tool(registry, history, everything)
    listed = await registry.dispatch(ToolCall(id="1", name="rollback", arguments={}))
    assert f"{sha} t1: a b.md" in listed
    restored = await registry.dispatch(
        ToolCall(id="2", name="rollback", arguments={"turn": sha, "path": "other.md"})
    )
    assert restored == f"restored other.md to before {sha}"
    assert not (tmp_path / "other.md").exists()


async def test_a_chat_that_reads_only_itself_lists_only_its_own_turns(
    tmp_path: Path,
) -> None:
    """Commits an older release made quote what was said in the chat."""
    history, _ = await two_turns(tmp_path)
    (tmp_path / "c.md").write_text("c")
    sha = await history.commit_turn("t2")
    registry = ToolRegistry()
    register_rollback_tool(registry, history, own_only)
    call = ToolCall(id="1", name="rollback", arguments={})
    listed = await registry.dispatch(call, ToolContext("t2", "web"))
    assert listed == f"this chat's recent turns:\n{sha} t2: c.md"
    message = Message(channel="web", thread_key="t2", sender="owner", text="")
    assert await rollback_command(history, own_only)("", message) == listed
    # Named like the start of another's line, or with no turn of its own.
    for thread in ("t1", "t1: a b.md and 1 more", "t3"):
        told = await registry.dispatch(call, ToolContext(thread, "web"))
        assert "t2" not in told and ("t1: a" in told) is (thread == "t1"), thread
    assert await registry.dispatch(call) == "no turns of this chat's own"
