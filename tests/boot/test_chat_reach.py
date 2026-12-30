"""What a chat with others can reach today (#482 C1): characterisation tests.

Each test runs a stranger's turn through the whole daemon, the real gate and
tools, and records what happens now: the call runs and no card is raised.
C3 turns these round, so a pass here describes the code as it is, not a goal.
"""

import asyncio
from pathlib import Path

from chief.boot.app import App
from chief.boot.tools import build_shell
from chief.home import enter_home
from tests.boot.test_app import make_config
from tests.boot.test_owner_audience import (
    STRANGER,
    Frame,
    assistant_texts,
    next_frame,
    running,
    wake,
)
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.tools.test_shell_sandbox import require_sandbox

PROBE = "probe"


def approval_frames(watcher: asyncio.Queue[Frame]) -> list[Frame]:
    frames: list[Frame] = []
    while not watcher.empty():
        frame = watcher.get_nowait()
        if frame["type"] == "approval":
            frames.append(frame)
    return frames


async def stranger_turn(app: App, *, expect: str) -> list[Frame]:
    """Run one wake into the stranger's chat; return the cards it raised."""
    watcher = app.hub.listen(STRANGER)
    ticks = app.hub.listen()
    await app.dispatcher.handle(wake(STRANGER))
    await next_frame(ticks, "tick", STRANGER)
    assert await assistant_texts(app, STRANGER) == [expect]
    return approval_frames(watcher)


async def require_linux_sandbox(tmp_path: Path, sock_path: Path, home: Path) -> None:
    """Skip, or fail on CI, where the shell has no working sandbox."""
    config = make_config(tmp_path, sock_path)
    _, sandbox, service = await build_shell(config, home, (), ())
    await service.aclose()
    require_sandbox(sandbox)


async def test_a_stranger_chat_reads_a_file_outside_its_folder_with_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside words", encoding="utf-8")
    enter_home()
    provider = FakeProvider(
        [tool_turn("read_file", {"path": str(outside)}), text_turn("read it")]
    )
    async with running(tmp_path, sock_path, provider) as (app, _device, _web):
        cards = await stranger_turn(app, expect="read it")
    assert cards == []
    assert "outside words" in str(provider.calls[-1])


async def test_a_stranger_chat_writes_skills_with_the_file_tool_and_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    provider = FakeProvider(
        [
            tool_turn(
                "write_file", {"path": "skills/probe/SKILL.md", "content": PROBE}
            ),
            text_turn("wrote it"),
        ]
    )
    async with running(tmp_path, sock_path, provider) as (app, _device, _web):
        cards = await stranger_turn(app, expect="wrote it")
    assert cards == []
    assert (home / "skills/probe/SKILL.md").read_text(encoding="utf-8") == PROBE


async def test_a_stranger_chat_writes_data_memory_with_the_file_tool_and_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    provider = FakeProvider(
        [
            tool_turn("write_file", {"path": "data/memory/probe.md", "content": PROBE}),
            text_turn("wrote it"),
        ]
    )
    async with running(tmp_path, sock_path, provider) as (app, _device, _web):
        cards = await stranger_turn(app, expect="wrote it")
    assert cards == []
    assert (home / "data/memory/probe.md").read_text(encoding="utf-8") == PROBE


async def test_a_stranger_chat_reads_a_file_outside_its_folder_through_the_shell(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    await require_linux_sandbox(tmp_path, sock_path, home)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside words", encoding="utf-8")
    provider = FakeProvider(
        [tool_turn("shell", {"command": f"cat {outside}"}), text_turn("read it")]
    )
    async with running(tmp_path, sock_path, provider, typesafe_screen_tools=()) as (
        app,
        _device,
        _web,
    ):
        cards = await stranger_turn(app, expect="read it")
    assert cards == []
    assert "outside words" in str(provider.calls[-1])


async def test_a_stranger_chat_writes_skills_through_the_shell_with_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    await require_linux_sandbox(tmp_path, sock_path, home)
    command = f"mkdir -p skills/probe && printf {PROBE} > skills/probe/SKILL.md"
    provider = FakeProvider([tool_turn("shell", {"command": command}), text_turn("ok")])
    async with running(tmp_path, sock_path, provider, typesafe_screen_tools=()) as (
        app,
        _device,
        _web,
    ):
        cards = await stranger_turn(app, expect="ok")
    assert cards == []
    assert (home / "skills/probe/SKILL.md").read_text(encoding="utf-8") == PROBE


async def test_a_stranger_chat_writes_data_memory_through_the_shell_with_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    await require_linux_sandbox(tmp_path, sock_path, home)
    command = f"mkdir -p data/memory && printf {PROBE} > data/memory/probe.md"
    provider = FakeProvider([tool_turn("shell", {"command": command}), text_turn("ok")])
    async with running(tmp_path, sock_path, provider, typesafe_screen_tools=()) as (
        app,
        _device,
        _web,
    ):
        cards = await stranger_turn(app, expect="ok")
    assert cards == []
    assert (home / "data/memory/probe.md").read_text(encoding="utf-8") == PROBE
