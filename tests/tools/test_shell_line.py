"""The private line from a chat's shell to the daemon, over real shells."""

import asyncio
import json
import os
import shlex
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from chief.home import code_dir
from chief.tools import ToolContext
from chief.tools.shell.host import resolve_shell
from chief.tools.shell.line import ASK_LIMIT
from chief.tools.shell.service import ShellKey, ShellService

# What a program in the shell does, without the skill's script.
ASK = """
import json, os, socket, sys
line = socket.socket(fileno=os.dup(int(os.environ["CHIEF_LINE"])))
line.sendall(sys.argv[1].encode() + b"\\n")
print(line.makefile().readline().strip())
"""


def ask(question: str) -> str:
    return shlex.join([sys.executable, "-c", ASK, question])


@pytest.fixture
async def shells(tmp_path: Path) -> AsyncIterator[ShellService]:
    async def answer(thread: str, asked: dict[str, Any]) -> dict[str, Any]:
        if asked.get("fail"):
            raise RuntimeError("broken")
        return {"you": thread, "asked": asked}

    service = ShellService(str(tmp_path), 10.0, ASK_LIMIT * 4, answer=answer)
    yield service
    await service.aclose()


async def test_each_shell_is_known_by_its_line_whatever_it_says(
    shells: ShellService,
) -> None:
    for thread in ("web:a", "web:b"):
        claim = '{"id": 7, "you": "web:main", "thread": "web:main"}'
        out = (await shells.run(thread, ask(claim)))["stdout"]
        assert f'"you": "{thread}"' in out
        assert '"id": 7' in out


async def test_a_shell_of_no_thread_gets_no_answers(shells: ShellService) -> None:
    out = (await shells.run(shells.key_for(None), ask("{}")))["stdout"]
    assert "belongs to no chat" in out and "you" not in out


async def test_subagents_and_scheduled_commands_ask_as_their_thread(
    shells: ShellService,
) -> None:
    subagents = shells.key_for(ToolContext("web:a", "web", subagent="sub:1"))
    for key in (subagents, ShellKey("web:a", schedule=3)):
        await shells.run(key, "KEPT=yes")
        assert '"you": "web:a"' in (await shells.run(key, ask("{}")))["stdout"]
    # Each has a shell of its own all the same.
    assert (await shells.run("web:a", "echo $KEPT"))["stdout"] == ""


@pytest.mark.parametrize(
    "name", ["subagents of web:main", "default", "cron:1", "ShellKey('web:main')"]
)
async def test_a_threads_name_never_makes_it_another_thread(
    shells: ShellService, name: str
) -> None:
    for context in (ToolContext(name, "web"), ToolContext(name, "web", "sub:1")):
        out = (await shells.run(shells.key_for(context), ask("{}")))["stdout"]
        assert json.loads(out)["you"] == name


async def test_bad_questions_and_a_failing_answer_leave_the_line_open(
    shells: ShellService,
) -> None:
    for question, told in (
        ("not json", "one JSON object"),
        ("[1]", "one JSON object"),
        ("[" * 50_000, "one JSON object"),
        ('{"fail": true}', "its log says why"),
    ):
        assert told in (await shells.run("web:a", ask(question)))["stdout"]
    assert '"you": "web:a"' in (await shells.run("web:a", ask("{}")))["stdout"]


async def test_too_long_a_question_closes_only_that_shells_line(
    shells: ShellService,
) -> None:
    await shells.run("web:b", ask("{}"))
    flood = "import os; os.write(int(os.environ['CHIEF_LINE']), b'x' * 400_000)"
    await shells.run("web:a", shlex.join([sys.executable, "-c", flood]))
    assert "you" not in (await shells.run("web:a", ask("{}")))["stdout"]
    assert '"you": "web:b"' in (await shells.run("web:b", ask("{}")))["stdout"]


async def test_a_new_shell_gets_a_new_line_and_the_old_ones_file_goes(
    shells: ShellService,
) -> None:
    lock = (await shells.run("web:a", "echo $CHIEF_LINE_LOCK"))["stdout"]
    assert Path(lock).exists()
    await shells.run("web:a", "kill -9 $$")
    assert '"you": "web:a"' in (await shells.run("web:a", ask("{}")))["stdout"]
    assert not Path(lock).exists()
    fresh = (await shells.run("web:a", "echo $CHIEF_LINE_LOCK"))["stdout"]
    await shells.aclose()
    assert not Path(fresh).exists()


async def test_no_line_without_an_answerer_or_in_a_network_run(
    shells: ShellService, tmp_path: Path
) -> None:
    show = 'echo "[$CHIEF_LINE]"'
    ran = await shells.run("web:a", show, network_cwd=str(tmp_path))
    assert ran["stdout"] == "[]"
    bare = ShellService(str(tmp_path), 10.0, 1000)
    try:
        assert (await bare.run("web:a", show))["stdout"] == "[]"
    finally:
        await bare.aclose()


@pytest.mark.parametrize("cancels", [0, 2])
async def test_closing_never_cancels_an_answer_in_progress(
    tmp_path: Path, cancels: int
) -> None:
    """Cancelled inside a database call, it would strand the connection."""
    asked, ended = asyncio.Event(), []

    async def slow(thread: str, question: dict[str, Any]) -> dict[str, Any]:
        asked.set()
        try:
            await asyncio.sleep(0.8)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        ended.append("finished")
        return {}

    service = ShellService(str(tmp_path), 10.0, 1000, answer=slow)
    running = asyncio.create_task(service.run("web:a", ask("{}")))
    await asyncio.wait_for(asked.wait(), 10)
    for _ in range(cancels):  # as a dispatcher that stops does, every second
        running.cancel()
        await asyncio.sleep(0.2)  # past the time the command gets to end
    assert ended == []
    await service.aclose()
    if cancels:
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        await running
    assert ended == ["finished"]


# Asks until it is ended, and notes each answer and each moment it still runs.
KEEP_ASKING = """
import os, pathlib, socket, sys, time
line = socket.socket(fileno=os.dup(int(os.environ["CHIEF_LINE"])))
answers = line.makefile()
out = pathlib.Path(sys.argv[1])
while True:
    try:
        line.sendall(b"{}\\n")
        said = answers.readline()
    except OSError:
        said = ""
    with out.open("a") as file:
        file.write(said.strip() + "\\n")
    time.sleep(0.02)
"""


async def lines_of(file: Path) -> list[str]:
    async with asyncio.timeout(10):
        while not file.exists() or not file.read_text():
            await asyncio.sleep(0.02)
    return file.read_text().splitlines()


@pytest.mark.parametrize(
    "key",
    [
        ShellKey("web:a"),
        ShellKey("web:a", subagents=True),
        # Idle: a kept command goes on only while it runs.
        ShellKey("web:a", schedule=3),
    ],
)
async def test_a_program_left_in_a_gone_chats_shell_ends_and_hears_nothing_more(
    shells: ShellService, tmp_path: Path, key: ShellKey
) -> None:
    def left(name: str) -> str:
        return shlex.join([sys.executable, "-c", KEEP_ASKING, str(tmp_path / name)])

    await shells.run(key, f"{left('gone')} > /dev/null 2>&1 &")
    await shells.run("web:b", f"{left('kept')} > /dev/null 2>&1 &")
    assert "web:a" in (await lines_of(tmp_path / "gone"))[0]
    shells.forget_chat("web:a")
    heard = [line for line in await lines_of(tmp_path / "gone") if line]
    # A chat by the same name gets a shell of its own.
    assert '"you": "web:a"' in (await shells.run("web:a", ask("{}")))["stdout"]
    await asyncio.sleep(0.4)
    ran = await lines_of(tmp_path / "gone")
    assert len([line for line in ran if line]) <= len(heard) + 1
    others = len(await lines_of(tmp_path / "kept"))
    await asyncio.sleep(0.3)
    assert await lines_of(tmp_path / "gone") == ran
    assert len(await lines_of(tmp_path / "kept")) > others


@pytest.mark.parametrize("ended_by", ["the chat's delete", "its next command"])
async def test_what_a_shell_left_when_it_ended_by_itself_is_ended_too(
    shells: ShellService, tmp_path: Path, ended_by: str
) -> None:
    beat = tmp_path / "beat"
    loop = f"while :; do echo x >> {beat}; sleep 0.05; done"
    await shells.run("web:a", f"({loop}) & (sleep 0.3; kill -9 $$) &")
    await asyncio.sleep(0.8)
    before = len(await lines_of(beat))
    await asyncio.sleep(0.3)
    assert len(await lines_of(beat)) > before  # it outlived its shell
    if ended_by == "its next command":
        await shells.run("web:a", "true")
    else:
        shells.forget_chat("web:a")
    await asyncio.sleep(0.4)
    left = await lines_of(beat)
    await asyncio.sleep(0.3)
    assert await lines_of(beat) == left


async def test_another_program_with_an_ended_shells_number_is_left_alone(
    shells: ShellService,
) -> None:
    await shells.run("web:a", "(sleep 0.2; kill -9 $$) &")
    await asyncio.sleep(0.6)
    other = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        assert shells._host is not None
        shell = shells._host._shells[ShellKey("web:a")]
        assert shell._proc is not None and shell._proc.returncode is not None
        shell._proc.pid = other.pid
        await shell.close()
        await asyncio.sleep(0.2)
        assert other.returncode is None
    finally:
        other.kill()
        await other.wait()


async def test_no_answer_is_given_from_the_moment_a_chat_is_gone(
    tmp_path: Path,
) -> None:
    asked, finish = asyncio.Event(), asyncio.Event()

    async def slow(thread: str, question: dict[str, Any]) -> dict[str, Any]:
        asked.set()
        await finish.wait()
        return {"secret": "of the next chat"}

    service = ShellService(str(tmp_path), 10.0, 1000, answer=slow)
    out = tmp_path / "out"
    running = asyncio.create_task(service.run("web:a", f"{ask('{}')} > {out}"))
    await asyncio.wait_for(asked.wait(), 10)
    service.forget_chat("web:a")
    finish.set()
    await asyncio.wait_for(running, 10)
    await service.aclose()
    assert "secret" not in out.read_text()


async def test_a_command_waiting_for_a_gone_chats_shell_never_runs(
    shells: ShellService, tmp_path: Path
) -> None:
    first = asyncio.create_task(shells.run("web:a", "sleep 5"))
    await asyncio.sleep(0.3)
    second = asyncio.create_task(shells.run("web:a", f"touch {tmp_path}/ran"))
    await asyncio.sleep(0.3)
    shells.forget_chat("web:a")
    assert (await first)["exit_code"] == 137
    late = await second
    assert late["exit_code"] == 137 and "deleted" in late["stderr"]
    assert not (tmp_path / "ran").exists()


async def test_a_command_still_picking_its_walls_never_runs_once_it_is_gone(
    shells: ShellService, tmp_path: Path
) -> None:
    release = asyncio.Event()

    async def reads_all(thread: str) -> bool:
        await release.wait()
        return False

    shells.own_argv, shells.reads_all = resolve_shell(), reads_all
    keys = [ShellKey("web:a", schedule=3), ShellKey("web:b"), ShellKey("web:c")]
    runs = [
        asyncio.create_task(shells.run(key, f"touch {tmp_path}/{key.thread}"))
        for key in keys
    ]
    await asyncio.sleep(0)
    shells.forget_schedule(3)
    shells.forget_chat("web:b")
    release.set()

    scheduled, gone, kept = await asyncio.gather(*runs)
    for result in (scheduled, gone):
        assert result["exit_code"] == 137 and "deleted" in result["stderr"]
    assert kept["exit_code"] == 0
    assert [path.name for path in tmp_path.glob("web:*")] == ["web:c"]


async def test_a_kept_commands_run_goes_on_unheard_when_its_chat_goes(
    shells: ShellService, tmp_path: Path
) -> None:
    heard, go, beat = tmp_path / "heard", tmp_path / "go", tmp_path / "beat"
    history = code_dir() / "core-skills/chat-history/scripts/history.py"
    chats = shlex.join([sys.executable, str(history), "chats"])
    command = (
        f"(while :; do echo x >> {beat}; sleep 0.05; done) > /dev/null 2>&1 & "
        f"{ask('{}')} > {heard}; while [ ! -e {go} ]; do sleep 0.05; done; "
        f"{chats}; {chats}; true"
    )
    kept = asyncio.create_task(shells.run(ShellKey("web:a", schedule=3), command))
    assert '"you": "web:a"' in (await lines_of(heard))[0]

    shells.forget_chat("web:a")
    go.touch()

    result = await kept
    assert result["exit_code"] == 0
    # A new chat by that name must not be asked for through the old one's command.
    assert "you" not in result["stdout"]
    # The first is cut off while it waits, the second finds the line already closed.
    assert result["stderr"].count("chief closed the line") == 2
    assert "Traceback" not in result["stderr"]
    # Once it has run, what it left running is ended with its shell.
    await asyncio.sleep(0.4)
    left = await lines_of(beat)
    await asyncio.sleep(0.3)
    assert await lines_of(beat) == left


async def test_a_kept_command_still_picking_its_walls_runs_as_no_chat(
    shells: ShellService,
) -> None:
    release = asyncio.Event()

    async def reads_all(thread: str) -> bool:
        await release.wait()
        return True

    shells.argv, shells.own_argv, shells.reads_all = ("false",), ("sh",), reads_all
    key = ShellKey("web:a", schedule=3)
    run = asyncio.create_task(shells.run(key, ask("{}")))
    await asyncio.sleep(0)
    shells.forget_chat("web:a")
    release.set()

    result = await run
    assert result["exit_code"] == 0 and "belongs to no chat" in result["stdout"]


@pytest.mark.parametrize("running", [False, True], ids=["idle", "running"])
async def test_a_schedules_next_run_after_its_chat_goes_opens_a_new_shell(
    shells: ShellService, tmp_path: Path, running: bool
) -> None:
    key = ShellKey("web:a", schedule=3)
    started, go = tmp_path / "started", tmp_path / "go"
    wait = f"while [ ! -e {go} ]; do sleep 0.05; done"
    command = f"echo $CHIEF_LINE_LOCK; echo x > {started}; {wait}"
    first = asyncio.create_task(shells.run(key, command))
    if running:
        await lines_of(started)
    else:
        go.touch()
        await first

    shells.forget_chat("web:a")
    go.touch()
    old = (await first)["stdout"]

    ran = await shells.run(key, "echo ok")
    assert (ran["stdout"], ran["exit_code"]) == ("ok", 0)
    assert (await shells.run(key, "echo $CHIEF_LINE_LOCK"))["stdout"] != old


async def test_a_schedules_shell_goes_with_the_schedule_alone(
    shells: ShellService,
) -> None:
    kept = (ShellKey("web:a"), ShellKey("web:a", schedule=4))
    for key in (*kept, ShellKey("web:a", schedule=3), ShellKey(None, schedule=3)):
        await shells.run(key, "KEPT=yes")
    shells.forget_schedule(3)
    for key in kept:
        assert (await shells.run(key, "echo $KEPT"))["stdout"] == "yes"
    for thread in ("web:a", None):
        key = ShellKey(thread, schedule=3)
        assert (await shells.run(key, "echo $KEPT"))["stdout"] == ""


async def test_the_daemons_end_is_not_inherited_by_other_programs(
    shells: ShellService,
) -> None:
    await shells.run("web:a", "true")
    listing = "ls -l /dev/fd/ 2>/dev/null | grep -c socket"
    process = await asyncio.create_subprocess_shell(
        listing, stdout=asyncio.subprocess.PIPE, env=dict(os.environ)
    )
    assert (await process.communicate())[0].strip() == b"0"
