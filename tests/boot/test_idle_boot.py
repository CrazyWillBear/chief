"""Idle compaction through build_app: the service runs and /idle-compact answers."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from chief.boot.app import build_app
from tests.agent.test_compaction import chat
from tests.boot.test_app import boot, make_config, read_finals, send_frame, shutdown
from tests.fakes import FakeProvider, text_turn


async def test_the_command_exists_and_reads_the_configured_global(
    tmp_path: Path, sock_path: Path
) -> None:
    config = make_config(tmp_path, sock_path, compaction_idle_global_s=7200)
    app, streams = await boot(config, FakeProvider([]))
    try:
        assert app.idle_service.global_s == 7200
        send_frame(streams, "/idle-compact", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == (
            "idle compact: 2h (global) — starts after its next turn"
        )
        send_frame(streams, "/help", thread="t1")
        assert "/idle-compact" in (await read_finals(streams, 1))[0]["text"]
    finally:
        await shutdown(app, streams)


async def test_a_thread_already_overdue_at_boot_compacts_on_the_first_pass(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("the note")])
    app = await build_app(make_config(tmp_path, sock_path), provider=provider)
    await app.store.ensure_session("old", "cli")
    await app.store.append("old", chat(20))
    await app.store.mark_turn_ended("old", datetime.now(UTC) - timedelta(days=1))
    await app.store.set_idle_compact_s("old", 3600)
    await app.start()
    try:
        for _ in range(200):  # wait for the committed state, not the model call
            state = await app.store.idle_state("old")
            if state is not None and state.compacted:
                break
            await asyncio.sleep(0.02)
        assert len(await app.store.load("old")) == 11
    finally:
        await app.stop()
