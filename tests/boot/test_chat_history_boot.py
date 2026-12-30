"""The chat-history script in the booted daemon's own sandboxed shells."""

import json
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App, build_app
from chief.home import code_dir
from chief.persistence.db import make_session_factory
from chief.persistence.session_files import SETTINGS_FILE, session_dir
from chief.persistence.state_dir import database_file
from chief.persistence.store import MessageStore
from tests.boot.test_app import make_config
from tests.fakes import FakeProvider

SCRIPT = code_dir() / "core-skills/chat-history/scripts/history.py"
OWNER, PERSON = "web:main", "+15550000001"
ASK_AND_LEAVE = """
import os
os.write(int(os.environ["CHIEF_LINE"]), b'{"query": "chats", "id": "gone"}\\n')
"""


async def run(app: App, thread: str, *args: str) -> dict[str, Any]:
    command = shlex.join([sys.executable, str(SCRIPT), *args])
    return await app.shell_service.run(thread, command, timeout=15)


async def test_each_chats_shell_reads_what_its_permissions_say(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config = make_config(tmp_path, sock_path)
    app = await build_app(config, provider=FakeProvider([]))
    store = MessageStore(make_session_factory(app.engine))
    try:
        await store.ensure_session("web:other", "web")
        await store.ensure_session(PERSON, "imessage")
        for thread in (OWNER, "web:other", PERSON):
            message = {"role": "user", "content": f"plan of {thread}"}
            await store.append(thread, [message])

        async def found(thread: str) -> set[str]:
            answer = await run(app, thread, "search", "plan", "--json")
            assert answer["exit_code"] == 0, answer["stderr"]
            return {m["chat"] for m in json.loads(answer["stdout"])["messages"]}

        everyone = {OWNER, "web:other", PERSON}
        assert await found(OWNER) == everyone
        assert await found(PERSON) == {PERSON}
        # Read live: no restart, and no new shell.
        path = session_dir("web:other") / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("permissions: {chats: own}\n")
        assert await found("web:other") == {"web:other"}
        path.write_text("tools: {set: basic}\n")
        assert await found("web:other") == {"web:other"}
        path.write_text("tools: {set: full}\n")
        assert await found("web:other") == everyone

        refused = await run(app, PERSON, "read", OWNER)
        assert refused["exit_code"] != 0 and "only its own" in refused["stderr"]
        read = await run(app, PERSON, "read")
        assert f"plan of {PERSON}" in read["stdout"]
        subagent = await run(app, "default", "chats")
        assert "a subagent can't" in subagent["stderr"]
        scheduled = await run(app, "cron:1", "chats")
        assert "only a chat's own shell" in scheduled["stderr"]
        database = database_file(config.db_path)
        assert database.exists()
        opened = await app.shell_service.run(OWNER, f"cat {database}")
        assert opened["exit_code"] != 0 and opened["stdout"] == ""
    finally:
        await app.stop()


async def test_many_questions_at_once_each_get_their_own_answer(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config = make_config(tmp_path, sock_path)
    app = await build_app(config, provider=FakeProvider([]))
    try:
        words = [f"word{n}" for n in range(8)]
        await MessageStore(make_session_factory(app.engine)).append(
            OWNER, [{"role": "user", "content": word} for word in words]
        )
        script = shlex.join([sys.executable, str(SCRIPT)])
        asks = " ".join(f"{script} search {word} > {word} &" for word in words)
        # One is gone before its answer comes, which the next one then finds.
        left = shlex.join([sys.executable, "-c", ASK_AND_LEAVE])
        await app.shell_service.run(OWNER, f"{left}; {asks} wait", timeout=30)
        assert [
            (tmp_path / word).read_text().rsplit(": ", 1)[-1].strip() for word in words
        ] == words
    finally:
        await app.stop()
