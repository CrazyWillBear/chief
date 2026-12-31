"""Each chat's auto-mode setting on disk: an old pin is written to its chat's file
at boot, boot drops the folder of a pin whose chat is gone, and a setting sent as a
new chat's first message is kept.

Through the real daemon boot, in its own working directory; only the model
provider is faked.
"""

import json
from pathlib import Path

import pytest

from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SessionFiles
from tests.boot.auto_mode import install_auto_mode
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import FakeProvider, text_turn

MODES = Path("data/hooks/auto-tool-approval/modes.json")


async def test_boot_writes_an_old_pin_to_its_chat_and_drops_one_for_a_gone_chat(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    config = make_config(
        tmp_path, sock_path, classifiers_dir=install_auto_mode(tmp_path, monkeypatch)
    )
    app, streams = await boot(config, FakeProvider([]))
    await app.store.ensure_session("web:kept", "web")
    await shutdown(app, streams)

    MODES.parent.mkdir(parents=True, exist_ok=True)
    old = {"global": False, "sessions": {"web:kept": True, "web:gone": True}}
    MODES.write_text(json.dumps(old))
    app, streams = await boot(config, FakeProvider([]))
    await shutdown(app, streams)

    assert SessionFiles().auto("web:kept") is True
    assert not session_dir("web:gone").exists()


async def test_off_sent_as_a_new_chats_first_message_outlives_the_next_one(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    MODES.parent.mkdir(parents=True, exist_ok=True)
    MODES.write_text(json.dumps({"global": True}))
    config = make_config(
        tmp_path, sock_path, classifiers_dir=install_auto_mode(tmp_path, monkeypatch)
    )
    app, streams = await boot(config, FakeProvider([text_turn("ok")]))
    try:
        send_frame(streams, "/auto-mode-this-session off")
        await read_finals(streams, 1)
        assert await app.store.channel("cli:t1") == "cli"

        send_frame(streams, "hi")
        await read_finals(streams, 1)
        assert SessionFiles().auto("cli:t1") is False
    finally:
        await shutdown(app, streams)
