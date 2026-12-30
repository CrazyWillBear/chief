"""The programs that send iMessages, stood in for by scripts on ``PATH``."""

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from chief.adapters.imessage_send import run_imsg_subprocess, run_jxa_subprocess

SENDERS = pytest.mark.parametrize(
    ("program", "send", "arguments"),
    [
        ("imsg", lambda: run_imsg_subprocess("send", "a; b"), ["send", "a; b"]),
        (
            "osascript",
            lambda: run_jxa_subprocess("code", ("a; b",)),
            ["-l", "JavaScript", "-e", "code", "a; b"],
        ),
    ],
)
Send = Callable[[], Awaitable[str]]


def stand_in(
    monkeypatch: pytest.MonkeyPatch, folder: Path, name: str, body: str
) -> None:
    program = folder / name
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))


@SENDERS
async def test_a_sender_passes_its_arguments_whole_and_returns_the_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    program: str,
    send: Send,
    arguments: list[str],
) -> None:
    stand_in(monkeypatch, tmp_path, program, "printf '%s\\n' \"$@\"")
    assert (await send()).splitlines() == arguments


@SENDERS
async def test_a_failed_send_raises_with_the_programs_own_words(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    program: str,
    send: Send,
    arguments: list[str],
) -> None:
    stand_in(monkeypatch, tmp_path, program, "echo 'no such chat' >&2; exit 1")
    with pytest.raises(RuntimeError, match=f"^{program} failed: no such chat$"):
        await send()
