"""Read marks in the booted daemon: moved by the owner's phone, and started at boot."""

import sqlite3
import time
from pathlib import Path

import pytest

from chief.persistence.state_dir import database_file
from chief.web.view import has_news
from tests.adapters.test_imessage import OWNER, chat_db_date
from tests.boot.test_app import boot, make_config, shutdown
from tests.boot.test_imessage_approvals_boot import fake_messages, until
from tests.fakes import FakeProvider


async def test_a_text_read_on_the_phone_moves_the_chats_mark(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages, _sent = fake_messages(tmp_path, monkeypatch)
    config = make_config(
        tmp_path,
        sock_path,
        imessage_enabled=True,
        imessage_owner_handles=(OWNER,),
        imessage_db_path=messages.path,
        imessage_poll_seconds=0.05,
    )
    app, streams = await boot(config, FakeProvider([]))
    try:
        await app.store.append(OWNER, [{"role": "assistant", "content": "done"}])
        assert has_news((await app.store.unseen())[OWNER])
        frames = app.hub.listen()
        date = chat_db_date(time.time())
        messages.add_message(
            OWNER, "done", from_me=1, chat=OWNER, date=date, date_read=date
        )
        read = {"type": "read", "thread": OWNER}
        await until(lambda: not frames.empty() and frames.get_nowait() == read)
        assert await app.store.unseen() == {}
    finally:
        await shutdown(app, streams)


async def test_boot_marks_a_chat_with_no_read_mark_as_read(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path)
    app, streams = await boot(config, FakeProvider([]))
    await app.store.ensure_session("web:old", "web")
    await shutdown(app, streams)
    with sqlite3.connect(database_file(config.db_path)) as conn:
        conn.execute("UPDATE sessions SET read_to = NULL")

    app, streams = await boot(config, FakeProvider([]))
    try:
        # With no mark still, nothing after this would ever count as unread.
        await app.store.append("web:old", [{"role": "assistant", "content": "new"}])
        assert has_news((await app.store.unseen()).get("web:old", []))
    finally:
        await shutdown(app, streams)
