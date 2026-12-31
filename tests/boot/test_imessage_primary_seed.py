"""Boot makes the owner's iMessage primary row before any message arrives, so
that row must be seeded there too; otherwise its first turn would lack the
plain-text style note.
"""

from pathlib import Path

import pytest

from chief.home import code_dir
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import INSTRUCTIONS_FILE
from tests.adapters.test_imessage import OWNER
from tests.boot.test_app import boot, carding_config, shutdown
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider


async def test_boot_seeds_the_owners_imessage_primary_thread(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _sent = fake_messages(tmp_path, monkeypatch)
    config = carding_config(
        tmp_path,
        sock_path,
        imessage_enabled=True,
        imessage_owner_handles=(OWNER,),
        imessage_db_path=store.path,
        imessage_poll_seconds=0.05,
    )
    app, streams = await boot(config, FakeProvider([]))
    try:
        seeded = session_dir(OWNER) / INSTRUCTIONS_FILE
        template = code_dir() / "core-sessions" / "imessage" / INSTRUCTIONS_FILE
        assert seeded.read_text(encoding="utf-8") == template.read_text(
            encoding="utf-8"
        )
    finally:
        await shutdown(app, streams)
