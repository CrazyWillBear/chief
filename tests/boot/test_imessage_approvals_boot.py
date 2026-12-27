"""Whole-daemon approvals over iMessage (#367): a fake chat.db and a fake send."""

import asyncio
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

import chief.boot.wiring
from chief.adapters.imessage import IMessageAdapter
from chief.gate_text import pending_text
from tests.adapters.test_imessage import OWNER, FakeStore
from tests.boot.test_app import DAILY_CHECKIN, boot, carding_config, shutdown
from tests.fakes import FakeProvider, text_turn, tool_turn

ONCE_TAPBACK = 2001  # 👍
DENY_TAPBACK = 2002  # 👎


async def until(predicate: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(poll(), timeout=5)


def fake_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeStore, list[str]]:
    """Stand in for Messages.app; call before boot, so the adapter primes at
    the store's head. Returns the store and every text chief sends."""
    store = FakeStore(tmp_path / "chat.db")
    sent: list[str] = []

    async def run_jxa(script: str, argv: tuple[str, ...]) -> str:
        text = argv[1]
        sent.append(text)
        store.add_message(OWNER, text, from_me=1, chat=OWNER, guid=f"SENT{len(sent)}")
        return "sent"

    # The adapter is only built on macOS.
    monkeypatch.setattr(chief.boot.wiring, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        chief.boot.wiring, "IMessageAdapter", partial(IMessageAdapter, run_jxa=run_jxa)
    )
    return store, sent


@pytest.mark.parametrize(
    ("tapback", "final_text"),
    [(ONCE_TAPBACK, "done"), (DENY_TAPBACK, "ok")],
    ids=["once", "deny"],
)
async def test_imessage_tapback_answers_a_parked_card_and_the_result_is_a_turn(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tapback: int,
    final_text: str,
) -> None:
    store, sent = fake_messages(tmp_path, monkeypatch)
    provider = FakeProvider(
        [
            tool_turn("schedule", DAILY_CHECKIN),
            tool_turn("text_owner", {"text": "asked"}, "t1"),
            text_turn("waiting"),
            tool_turn("text_owner", {"text": final_text}, "t2"),
            text_turn("told them"),
        ]
    )
    config = carding_config(
        tmp_path,
        sock_path,
        imessage_enabled=True,
        imessage_owner_handles=(OWNER,),
        imessage_db_path=store.path,
        imessage_poll_seconds=0.05,
        imessage_mode="dedicated",
    )
    app, streams = await boot(config, provider)
    try:
        mark = len(sent)  # boot-time notices are not the thread's surface
        store.add_message(OWNER, "remind me daily", chat=OWNER)
        await until(lambda: "asked" in sent)  # the turn went on without an answer
        assert provider.calls[1][-1]["content"].endswith(pending_text(1))
        [(index, card)] = [(i, t) for i, t in enumerate(sent) if "(#1)" in t]

        store.add_message(
            OWNER,
            "Liked a message",
            tapback=tapback,
            target=f"p:0/SENT{index + 1}",
            chat=OWNER,
        )
        await until(lambda: final_text in sent)

        # Cards only: no "⚙" line and no approved/denied/expired message.
        assert sent[mark:] == [card, "asked", final_text]
        outcome = provider.calls[3][-1]["content"]
        schedules = await app.cron_service.list_enabled()
        if tapback == ONCE_TAPBACK:
            assert len(schedules) == 1
            assert "approved #1:" in outcome
        else:
            assert schedules == []
            assert "denied by the owner" in outcome
    finally:
        await shutdown(app, streams)
