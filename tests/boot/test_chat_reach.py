"""What a chat with others can reach (#482): only what its tool list offers.

Each test runs a stranger's turn through the whole daemon, the real gate and
tools, in a chat on the default ``texting`` list, which offers none of the tools
tried here. The call is refused before it runs: the model gets "not available here",
nothing is read or written, and no card is raised.
"""

import asyncio
from pathlib import Path

from chief.boot.app import App
from chief.home import enter_home
from tests.boot.test_owner_audience import (
    STRANGER,
    Frame,
    assistant_texts,
    next_frame,
    running,
    wake,
)
from tests.fakes import FakeProvider, text_turn, tool_turn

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


def refusal(provider: FakeProvider, name: str) -> None:
    """Assert the model was handed back the refusal for its call to ``name``."""
    results = [m for m in provider.calls[-1] if m["role"] == "tool"]
    assert results, "the model was never handed a tool result"
    assert results[-1]["content"] == f"error: tool '{name}' is not available here"


async def test_a_stranger_chat_is_offered_the_texting_list_and_no_skills(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    skill = home / "skills/probe/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(f"---\nname: {PROBE}\ndescription: d\n---\nbody\n")
    provider = FakeProvider([text_turn("hi")])
    async with running(tmp_path, sock_path, provider) as (app, _device, _web):
        await stranger_turn(app, expect="hi")
    assert {spec.name for spec in provider.tool_specs[0]} == {"reply", "send_msg"}
    assert "<skills>" not in provider.calls[0][0]["content"]


async def test_a_stranger_chat_cannot_read_a_file_outside_its_folder(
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
    refusal(provider, "read_file")
    assert "outside words" not in str(provider.calls[-1])


async def test_a_stranger_chat_cannot_write_skills_with_the_file_tool(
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
    refusal(provider, "write_file")
    assert not (home / "skills/probe/SKILL.md").exists()


async def test_a_stranger_chat_cannot_write_data_memory_with_the_file_tool(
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
    refusal(provider, "write_file")
    assert not (home / "data/memory/probe.md").exists()


async def test_a_stranger_chat_cannot_read_a_file_outside_its_folder_through_the_shell(
    tmp_path: Path, sock_path: Path
) -> None:
    enter_home()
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
    refusal(provider, "shell")
    assert "outside words" not in str(provider.calls[-1])


async def test_a_stranger_chat_cannot_write_skills_through_the_shell(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    command = f"mkdir -p skills/probe && printf {PROBE} > skills/probe/SKILL.md"
    provider = FakeProvider([tool_turn("shell", {"command": command}), text_turn("ok")])
    async with running(tmp_path, sock_path, provider, typesafe_screen_tools=()) as (
        app,
        _device,
        _web,
    ):
        cards = await stranger_turn(app, expect="ok")
    assert cards == []
    refusal(provider, "shell")
    assert not (home / "skills/probe/SKILL.md").exists()


async def test_a_stranger_chat_cannot_write_data_memory_through_the_shell(
    tmp_path: Path, sock_path: Path
) -> None:
    home = enter_home()
    command = f"mkdir -p data/memory && printf {PROBE} > data/memory/probe.md"
    provider = FakeProvider([tool_turn("shell", {"command": command}), text_turn("ok")])
    async with running(tmp_path, sock_path, provider, typesafe_screen_tools=()) as (
        app,
        _device,
        _web,
    ):
        cards = await stranger_turn(app, expect="ok")
    assert cards == []
    refusal(provider, "shell")
    assert not (home / "data/memory/probe.md").exists()
