"""``/autocompact`` through build_app: registered at boot, default kept on restart."""

from dataclasses import replace
from pathlib import Path

from chief.config import load_config
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import FakeProvider

# A window pinned here, so the boot never fetches OpenRouter's metadata: the 200k
# default must not be capped by a 60k fallback on an offline machine.
WINDOWS = {"test-model": 300_000}


async def test_the_default_it_sets_is_written_to_config_and_applies_after_a_restart(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, compaction_windows=WINDOWS)
    app, streams = await boot(config, FakeProvider([]))
    try:
        send_frame(streams, "/autocompact default 200", thread="t1")
        reply = (await read_finals(streams, 1))[0]["text"]
        assert reply.startswith("Default limit is now 200k tokens.")
        send_frame(streams, "/help", thread="t1")
        assert "/autocompact" in (await read_finals(streams, 1))[0]["text"]
    finally:
        await shutdown(app, streams)

    restarted = replace(
        load_config(Path("config.yaml")),
        db_path=tmp_path / "chief.db",
        socket_path=sock_path,
        compaction_windows=WINDOWS,
    )
    app, streams = await boot(restarted, FakeProvider([]))
    try:
        send_frame(streams, "/autocompact", thread="t2")
        reply = (await read_finals(streams, 1))[0]["text"]
        assert reply.startswith("Compacts at 200k tokens, the default.")
    finally:
        await shutdown(app, streams)
