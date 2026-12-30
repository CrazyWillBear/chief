"""The private line from a chat's shell to the daemon, over real shells."""

import asyncio
import os
import shlex
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from chief.tools import ToolContext
from chief.tools.shell.line import ASK_LIMIT
from chief.tools.shell.service import ShellService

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


async def test_subagents_shells_get_no_answers(shells: ShellService) -> None:
    keys = [
        await shells.key_for(None),
        await shells.key_for(ToolContext("web:a", "web", subagent="sub:1")),
        "subagents of web:a",
    ]
    for key in keys:
        out = (await shells.run(key, ask("{}")))["stdout"]
        assert "subagent" in out and "you" not in out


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


async def test_closing_waits_for_an_answer_in_progress(tmp_path: Path) -> None:
    """Cancelled inside a database call, it would strand the connection."""
    asked, ended = asyncio.Event(), []

    async def slow(thread: str, question: dict[str, Any]) -> dict[str, Any]:
        asked.set()
        try:
            await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        ended.append("finished")
        return {}

    service = ShellService(str(tmp_path), 10.0, 1000, answer=slow)
    running = asyncio.create_task(service.run("web:a", ask("{}")))
    await asyncio.wait_for(asked.wait(), 10)
    await service.aclose()
    await running
    assert ended == ["finished"]


async def test_the_daemons_end_is_not_inherited_by_other_programs(
    shells: ShellService,
) -> None:
    await shells.run("web:a", "true")
    listing = "ls -l /dev/fd/ 2>/dev/null | grep -c socket"
    process = await asyncio.create_subprocess_shell(
        listing, stdout=asyncio.subprocess.PIPE, env=dict(os.environ)
    )
    assert (await process.communicate())[0].strip() == b"0"
