"""What a chat with others can reach (#482): only what its tool list offers.

Unless its docstring says otherwise, a test runs a stranger's turn through the
whole daemon, the real gate and tools, in a chat on the default ``texting`` list,
which offers none of the tools tried here. The call is refused before it runs: the
model gets "not available here", nothing is read or written, and no card is raised.
"""

import asyncio
from pathlib import Path
from typing import Any

from chief.boot.app import App
from chief.home import enter_home
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import ToolCall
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
HELD = "error: in this chat, file tools only reach"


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


def subagent_tools(app: App, thread: str, channel: str) -> Any:
    """The gated tools a subagent of ``thread`` gets, from the daemon's factory."""
    factory: Any = app.dispatcher._manager._tools_factory
    return factory(thread, channel, f"sub:{thread}:abc")


def file_call(name: str, **arguments: str) -> ToolCall:
    return ToolCall(id="1", name=name, arguments=arguments)


async def test_a_stranger_chats_subagent_is_held_to_the_chats_folder(
    tmp_path: Path, sock_path: Path
) -> None:
    """Drive the subagent's own tools, in a chat the owner gave the file tools."""
    outside = tmp_path / "outside.txt"
    outside.write_text("outside words", encoding="utf-8")
    home = enter_home()
    skill = home / "skills/probe/SKILL.md"
    memory = home / "data/memory/probe.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("kept")
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, _web):
        # Boot removes the folder of a chat it has no row for.
        folder = home / session_dir(STRANGER)
        folder.mkdir(parents=True)
        (folder / SETTINGS_FILE).write_text(
            "tools: {set: texting, on: [read_file, write_file, edit_file]}\n"
        )
        (folder / "note.txt").write_text("mine")
        tools = subagent_tools(app, STRANGER, "imessage")
        refused = [
            await tools.dispatch(call)
            for call in (
                file_call("read_file", path=str(outside)),
                file_call("write_file", path=str(skill), content=PROBE),
                file_call("edit_file", path=str(memory), old="kept", new=PROBE),
            )
        ]
        own = file_call("read_file", path=str(folder / "note.txt"))
        assert await tools.dispatch(own) == "mine"
    assert all(result.startswith(HELD) for result in refused), refused
    assert not skill.exists()
    assert memory.read_text() == "kept"


async def test_an_owner_chats_subagent_reaches_any_file(
    tmp_path: Path, sock_path: Path
) -> None:
    """Drive the subagent's own tools."""
    outside = tmp_path / "outside.txt"
    outside.write_text("outside words", encoding="utf-8")
    home = enter_home()
    skill = home / "skills/probe/SKILL.md"
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, _web):
        tools = subagent_tools(app, "web:main", "web")
        read = await tools.dispatch(file_call("read_file", path=str(outside)))
        wrote = await tools.dispatch(
            file_call("write_file", path=str(skill), content=PROBE)
        )
    assert read == "outside words"
    assert wrote.startswith("wrote")
    assert skill.read_text() == PROBE


async def test_a_file_call_that_says_no_chat_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    """Call the registry under the gate, which always says which chat it is."""
    outside = tmp_path / "outside.txt"
    outside.write_text("outside words", encoding="utf-8")
    enter_home()
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _device, _web):
        gated = subagent_tools(app, "web:main", "web")._inner
        read = await gated._registry.dispatch(
            file_call("read_file", path=str(outside)), None
        )
    assert read.startswith("error:")
    assert "outside words" not in read
