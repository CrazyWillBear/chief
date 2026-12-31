"""An old pin is written to its chat's file at boot, and boot drops the folder
of a pin whose chat is gone.

Through the real daemon boot, in its own working directory; only the model
provider is faked.
"""

import json
from pathlib import Path

import pytest

from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SessionFiles
from tests.boot.auto_mode import install_auto_mode
from tests.boot.test_app import boot, make_config, shutdown
from tests.fakes import FakeProvider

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
