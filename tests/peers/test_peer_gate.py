"""Which ``send_msg`` calls core allows itself, through the real daemon and gate.

The bundled auto-mode package is installed for real, so a call core does not
settle reaches its ``pre_tool`` hook: the judge with the mode on, a card with it
off. Only the model (the judge's answers included) and the devices are faked.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App
from chief.home import chief_home
from chief.peers.trust import between_owner_threads
from chief.persistence.models import PeerMessageRow
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolContext
from tests.boot.auto_mode import install_auto_mode
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    OWNER_HANDLE,
    STRANGER,
    Ticks,
    mail_in,
    owner,
    running,
)


async def _cancel(turn: asyncio.Task[Any]) -> None:
    """Cancel a turn and wait until it stops, before the app shuts down under it."""
    turn.cancel()
    with suppress(asyncio.CancelledError):
        await turn


JUDGE = "approval-model"


@pytest.fixture(params=["on", "off"])
def mode(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@asynccontextmanager
async def daemon(
    tmp_path: Path,
    sock_path: Path,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    **overrides: Any,
) -> AsyncIterator[App]:
    monkeypatch.chdir(chief_home())
    classifiers = install_auto_mode(tmp_path, monkeypatch)
    settings: dict[str, Any] = {
        "gate_approved": (),
        "classifiers_dir": classifiers,
        "models": {"default": "test-model", "approval": JUDGE},
        "typesafe_screen_tools": (),
        **overrides,
    }
    async with running(tmp_path, sock_path, provider, **settings) as (app, _d, _w):
        await app.dispatcher.handle(owner("cli", "cli:a", f"/auto-mode {mode}"))
        yield app


def outcomes(tmp_path: Path) -> list[str]:
    """The gate's audit outcome of every ``send_msg`` so far."""
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    entries = [json.loads(line) for line in lines]
    return [e["outcome"] for e in entries if e.get("tool") == "send_msg"]


async def carded(app: App, thread: str) -> None:
    """Wait until a ``send_msg`` card is open on ``thread``."""

    async def until() -> None:
        while not app.dispatcher._approvals.pending(thread):  # type: ignore[union-attr]
            await asyncio.sleep(0.01)

    await asyncio.wait_for(until(), timeout=5)


async def mailed(app: App, thread: str) -> None:
    """Wait until another session's message is in ``thread``'s transcript."""

    async def until() -> None:
        while not await mail_in(app, thread):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(until(), timeout=5)


def sending(to: str, verdict: str = "NONE") -> FakeProvider:
    """One session sends to ``to``; the judge, if asked, names ``verdict``."""
    provider = FakeProvider([])
    provider.route("<call>", [text_turn(verdict)])
    provider.route("from session", [text_turn("noted")])
    provider.route(
        "SEND-GO",
        [tool_turn("send_msg", {"to": to, "text": "check the logs"}), text_turn("ok")],
    )
    return provider


async def test_owner_sessions_message_each_other_with_no_card_and_no_hook(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    provider = sending("cli:b")
    async with daemon(tmp_path, sock_path, provider, monkeypatch, mode) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        await ticks.wait("cli:b")
        [message] = await mail_in(app, "cli:b")
        assert message["sender"] == "peer"
        assert "[untrusted content" not in message["content"]
    assert outcomes(tmp_path) == ["core:allow"]
    assert JUDGE not in provider.models


async def test_a_verified_sessions_message_to_an_owner_session_is_judged_when_on(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    provider = sending("cli:b")
    async with daemon(tmp_path, sock_path, provider, monkeypatch, mode) as app:
        await app.store.set_verified("cli:a", True)
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        await ticks.wait("cli:b")
        [message] = await mail_in(app, "cli:b")
        assert message["sender"] == "lead"
    if mode == "on":
        assert JUDGE in provider.models
        assert outcomes(tmp_path) == ["hook:auto-tool-approval:allow"]
    else:
        assert JUDGE not in provider.models
        assert outcomes(tmp_path) == ["core:allow"]


@pytest.mark.parametrize(
    ("channel", "sender", "to"),
    [("cli", "cli:a", STRANGER), ("imessage", STRANGER, "cli:b")],
    ids=["to-a-stranger", "from-a-stranger"],
)
async def test_a_message_from_or_to_a_non_owner_thread_is_judged_or_carded(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    channel: str,
    sender: str,
    to: str,
) -> None:
    provider = sending(to)
    async with daemon(tmp_path, sock_path, provider, monkeypatch, mode) as app:
        ticks = Ticks(app)
        turn = asyncio.create_task(
            app.dispatcher.handle(owner(channel, sender, "SEND-GO"))
        )
        # No judge clears a stranger's way into the owner's chats.
        if mode == "off" or sender == STRANGER:
            await carded(app, sender)
            assert await mail_in(app, to) == []
            # iMessage parks its card, cli blocks on it: nothing was allowed.
            assert outcomes(tmp_path) in ([], ["card:pending"])
            await _cancel(turn)
            return
        await turn
        await ticks.wait(to)
        [message] = await mail_in(app, to)
        assert message["sender"] == "peer"
        assert "[untrusted content" not in message["content"]
    assert outcomes(tmp_path) == ["hook:auto-tool-approval:allow"]
    assert provider.models.count(JUDGE) == 1


async def test_a_member_answer_to_an_outside_chat_still_cards_with_auto_mode_off(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([])
    provider.route("<call>", [text_turn("NONE")] * 3)
    provider.route(
        "SEND-LEAD",
        [tool_turn("send_msg", {"to": "web:a", "text": "SEND-GO"}), text_turn("ok")],
    )
    provider.route(
        "SEND-GO",
        [tool_turn("send_msg", {"to": STRANGER, "text": "answer"}), text_turn("ok")],
    )
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "off") as app:
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await app.dispatcher.handle(owner("web", "web:lead", "/squad new site"))
        await app.dispatcher.handle(owner("web", "web:lead", "/squad add site a"))
        await app.dispatcher.handle(
            owner("web", "web:lead", "/auto-mode-this-session off")
        )
        await app.store.save_mail(
            PeerMessageRow(
                id="m-1",
                sender=STRANGER,
                recipient="web:a",
                text="question",
                sender_label="peer",
                created_at=1.0,
            )
        )
        await app.store.set_verified("web:a", True)
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("web", "web:lead", "SEND-LEAD"))
        )

        async def until() -> None:
            while "card:pending" not in outcomes(tmp_path):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(until(), timeout=5)
        assert outcomes(tmp_path) == ["core:allow", "card:pending"]
        assert await mail_in(app, STRANGER) == []
        await _cancel(turn)


async def test_a_verified_chats_message_to_a_non_owner_thread_cards_with_auto_mode_off(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = sending(STRANGER)
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "off") as app:
        await app.store.set_verified("cli:a", True)
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        await carded(app, "cli:a")
        assert await mail_in(app, STRANGER) == []
        await _cancel(turn)


async def test_a_lead_message_to_the_owners_phone_is_carded_when_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = sending(OWNER_HANDLE, verdict="leak")
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        await app.store.set_verified("cli:a", True)
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        await carded(app, "cli:a")
        assert JUDGE in provider.models
        assert await mail_in(app, OWNER_HANDLE) == []
        await _cancel(turn)


async def test_a_lead_message_to_the_owners_phone_is_cleared_when_judge_passes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = sending(OWNER_HANDLE)
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        await app.store.set_verified("cli:a", True)
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        await ticks.wait(OWNER_HANDLE)
        [message] = await mail_in(app, OWNER_HANDLE)
        assert message["sender"] == "lead"
    assert outcomes(tmp_path) == ["hook:auto-tool-approval:allow"]


async def test_always_on_a_judged_lead_message_saves_no_rule(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([])
    provider.route("<call>", [text_turn("leak"), text_turn("leak")])
    provider.route("from session", [text_turn("noted")])
    send = tool_turn("send_msg", {"to": OWNER_HANDLE, "text": "check the logs"})
    provider.route("SEND-GO", [send, text_turn("ok"), send, text_turn("ok")])
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        await app.store.set_verified("cli:a", True)
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        await carded(app, "cli:a")
        [card] = app.dispatcher._approvals.pending("cli:a")  # type: ignore[union-attr]
        assert app.dispatcher.resolve_approval(
            owner("cli", "cli:a", f"always {card.id}")
        )
        await turn
        await mailed(app, OWNER_HANDLE)
        assert len(await mail_in(app, OWNER_HANDLE)) == 1
        # Nothing was saved, so the same send is judged and carded again.
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        await carded(app, "cli:a")
        assert provider.models.count(JUDGE) == 2
        await _cancel(turn)


async def test_always_ask_still_cards_a_message_between_owner_sessions(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with daemon(
        tmp_path,
        sock_path,
        sending("cli:b"),
        monkeypatch,
        "on",
        gate_always_ask=("send_msg",),
    ) as app:
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        await carded(app, "cli:a")
        assert await mail_in(app, "cli:b") == []
        await _cancel(turn)


async def test_a_message_to_a_subagent_is_judged_even_if_a_session_has_its_name(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = sending("sub:cli:a:abc123")
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        await app.store.ensure_session("sub:cli:a:abc123", "cli")
        await app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
    assert outcomes(tmp_path) == ["hook:auto-tool-approval:allow"]


@pytest.mark.parametrize(
    ("arguments", "subagent", "allowed"),
    [
        ({"to": "cli:b"}, None, True),
        ({}, "sub:cli:a:1", True),  # a subagent's default target, its parent
        ({}, None, False),
        ({"to": 5}, None, False),
        ({"to": "cli:nowhere"}, None, False),
    ],
)
async def test_the_rule_allows_only_two_known_owner_threads(
    store: MessageStore,
    arguments: dict[str, Any],
    subagent: str | None,
    allowed: bool,
) -> None:
    for thread in ("cli:a", "cli:b"):
        await store.ensure_session(thread, "cli")
    context = ToolContext("cli:a", "cli", subagent)

    async def rule(name: str) -> bool:
        call = ToolCall(id="c", name=name, arguments=arguments)
        return await between_owner_threads(store, lambda *_: True, call, context)

    assert await rule("send_msg") is allowed
    assert await rule("spawn_agent") is False


@pytest.mark.parametrize("field", ["cc", "bcc"])
async def test_a_copy_to_a_stranger_is_carded_though_the_to_is_the_owners(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    field: str,
) -> None:
    provider = FakeProvider([])
    provider.route("<call>", [text_turn("NONE")])
    provider.route(
        "SEND-GO",
        [
            tool_turn("send_msg", {"to": OWNER_HANDLE, field: [STRANGER], "text": "x"}),
            text_turn("ok"),
        ],
    )
    async with daemon(tmp_path, sock_path, provider, monkeypatch, mode) as app:
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        )
        if mode == "off":
            await carded(app, "cli:a")
            await _cancel(turn)
            assert await mail_in(app, STRANGER) == []
        else:
            await turn
        assert "core:allow" not in outcomes(tmp_path)
        assert (JUDGE in provider.models) is (mode == "on")


async def test_a_copy_to_the_owners_own_sessions_and_handle_is_core_allowed(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    provider = FakeProvider([])
    provider.route("from session", [text_turn("noted")])
    provider.route(
        "SEND-GO",
        [
            tool_turn("send_msg", {"to": OWNER_HANDLE, "cc": ["cli:b"], "text": "x"}),
            text_turn("ok"),
        ],
    )
    async with daemon(tmp_path, sock_path, provider, monkeypatch, mode) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("cli", "cli:a", "SEND-GO"))
        await ticks.wait("cli:b")
        await ticks.wait(OWNER_HANDLE)
    assert outcomes(tmp_path) == ["core:allow"]
    assert JUDGE not in provider.models


async def test_a_send_from_a_stranger_reaching_session_is_untrusted_per_receiver(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider([])
    provider.route("<call>", [text_turn("NONE")])
    provider.route("from session", [text_turn("noted")])
    provider.route(
        "TELL-BOTH",
        [
            tool_turn("send_msg", {"to": ["cli:b", "cli:c"], "text": "both"}),
            text_turn("ok"),
        ],
    )
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        for thread in ("cli:b", "cli:c"):
            await app.store.ensure_session(thread, "cli")
        # The owner set sending to On there, so neither a card nor the judge asks.
        SessionFiles().set_tools(STRANGER, {"send_msg": ["unasked"]})
        ticks = Ticks(app)
        await app.dispatcher.handle(owner("imessage", STRANGER, "TELL-BOTH"))
        for thread in ("cli:b", "cli:c"):
            await ticks.wait(thread)
            [message] = await mail_in(app, thread)
            assert message["sender"] == "system"
            assert "[untrusted content" in message["content"]


async def test_a_send_tool_switched_on_before_there_was_a_clearance_still_asks(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``on: [send_msg]`` only offers it, as it always did; the judge can't clear it."""
    provider = sending("cli:b")
    async with daemon(tmp_path, sock_path, provider, monkeypatch, "on") as app:
        await app.store.ensure_session("cli:b", "cli")
        SessionFiles().set_tools(STRANGER, {"send_msg": ["on"]})
        await app.dispatcher.handle(owner("imessage", STRANGER, "SEND-GO"))
        assert await mail_in(app, "cli:b") == []
    assert outcomes(tmp_path) == ["card:pending"]
