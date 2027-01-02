"""A member's tripped call: held, escalated by its leader, answered by the owner.

The real daemon, gate, judge hook, broker and database. Only the model and
TypeSafe's transport are stand-ins.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.provider.base import SENDER_KEY, ProviderEvent, ToolCall
from chief.restart.dropped_cards import tell_dropped
from tests.boot.test_auto_mode_checks import LEAK, write
from tests.fakes import text_turn, tool_turn
from tests.peers.test_peers import mail_in, owner
from tests.squads.test_lead_daemon import (
    ASK,
    LEADER,
    LEADER_CHAT,
    MEMBER,
    Squad,
    squad,
)
from tests.squads.test_squad_cards import cards, results
from tests.squads.test_squad_daemon import on_web
from tests.subagents.test_subagents_async import AGENT_MD, SUB_PROMPT, spawn

NOTICED = "risk check stopped a call"  # in the transcript of a leader told of one
ASKED = {"action": "escalate", "id": 1, "note": "the release needs it"}


async def eventually(done: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(5):
        while not await done():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def tripping(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    leader: list[list[ProviderEvent]] | None = None,
    path: Path | None = None,
    **overrides: Any,
) -> AsyncIterator[Squad]:
    """A squad whose judge finds a leak in web:a's write; ``leader`` is told so."""
    script = [write(path or tmp_path / "out.txt"), text_turn("carrying on")]
    script += [text_turn("ok") for _ in range(4)]
    async with squad(tmp_path, sock_path, monkeypatch, script, **overrides) as box:
        box.scores = {"leak": 0.9}
        box.provider.route(NOTICED, leader or [text_turn("noted") for _ in range(4)])
        yield box


async def hold(box: Squad) -> None:
    """Have web:a make its call, and its leader hear of it."""
    await box.wake()
    await box.ticks.wait(LEADER)


async def call_squad(app: App, thread: str, **args: Any) -> str:
    """Call the tool as a thread's agent would, through its gate."""
    session = await app.dispatcher._manager.get_or_create(thread, "web")
    return await session._tools.dispatch(ToolCall("c", "squad", args))


async def escalate(app: App, thread: str, **args: Any) -> str:
    return await call_squad(app, thread, **{"action": "escalate", **args})


async def tool_results(app: App, thread: str) -> list[str]:
    transcript = await app.store.load(thread)
    return [str(m["content"]) for m in transcript if m["role"] == "tool"]


async def yes(box: Squad, thread: str = LEADER) -> None:
    """Type the owner's yes; wait for the outcome to reach web:a."""
    assert box.app.dispatcher.resolve_approval(owner("web", thread, "yes 1"))
    await eventually(lambda: told(box))


async def told(box: Squad) -> bool:
    return bool(await results(box.app, MEMBER))


async def test_the_member_carries_on_and_only_its_leader_hears(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        lead = box.app.hub.listen(LEADER)
        await hold(box)
        [result] = await tool_results(box.app, MEMBER)
        assert result.startswith("held (#1)") and LEAK in result
        assert "leader was notified" in result
        assert (await box.app.store.load(MEMBER))[-1]["content"] == "carrying on"

        [mail] = await mail_in(box.app, LEADER)
        assert mail[SENDER_KEY] == SYSTEM
        for part in ("#1", MEMBER, "write_file", str(box.target), LEAK):
            assert part in str(mail["content"])

        frames = [lead.get_nowait()["type"] for _ in range(lead.qsize())]
        assert "approval" not in frames
        [card] = cards(box.app)
        broker = box.app.dispatcher._approvals
        assert card.held and broker is not None
        assert "no approvals waiting" in await on_web(box.app, "/approvals", "web:main")
        assert broker.answer(1, "yes") is False
        for thread in (LEADER, MEMBER):
            typed = owner("web", thread, "yes 1")
            assert box.app.dispatcher.resolve_approval(typed) is False
        assert not box.target.exists()


async def test_the_leader_escalates_and_the_owners_yes_runs_the_original_call(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader = [tool_turn("squad", ASKED), text_turn("asked the owner")]
    async with tripping(tmp_path, sock_path, monkeypatch, leader) as box:
        lead = box.app.hub.listen(LEADER)
        await hold(box)
        frames = [lead.get_nowait() for _ in range(lead.qsize())]
        [shown] = [frame for frame in frames if frame["type"] == "approval"]
        assert shown["question"].startswith("member a: approve tool call write_file(")
        assert shown["title"].startswith("Member a: ")
        assert LEAK in shown["note"] and ASKED["note"] in shown["note"]
        assert dict(shown["args"]) == {"path": str(box.target), "content": "x"}
        assert "#1 web:a (answer in web:lead)" in await on_web(
            box.app, "/approvals", "web:lead"
        )
        assert not box.target.exists()

        await yes(box)
        assert box.target.read_text() == "x"
        [outcome] = await results(box.app, MEMBER)
        assert outcome.startswith("approved #1: write_file")
        prefix = "hook:auto-tool-approval:ask+card"
        states = ("pending", "held", "once")
        assert box.calls("write_file") == [f"{prefix}:{state}" for state in states]


async def test_the_members_report_tells_held_calls_from_those_the_owner_was_asked(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        second = [write(tmp_path / "two.txt"), text_turn("carrying on")]
        box.provider.route("SECOND-GO", second)

        async def member_line() -> str:
            report = await call_squad(box.app, LEADER, action="members")
            return report.splitlines()[-1]

        await hold(box)
        assert "): held #1; last active" in await member_line()
        await escalate(box.app, LEADER, id=1)
        assert "): waiting for approval #1; last active" in await member_line()
        await box.app.dispatcher.handle(Message("web", SYSTEM, MEMBER, "SECOND-GO"))
        assert "): held #2; waiting for approval #1; last" in await member_line()


async def test_only_the_members_own_leader_escalates_and_only_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        app = box.app
        for thread in ("web:boss", "web:b", "web:other"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new two --leader boss", "web:main")
        await on_web(app, "/squad add two b", "web:main")
        await hold(box)

        for thread in ("web:boss", "web:b", "web:other", MEMBER):
            assert (await escalate(app, thread, id=1)).startswith("error: ")
        assert (await escalate(app, LEADER, id=9)).startswith("error: ")
        assert (await escalate(app, LEADER)).startswith("error: ")
        assert (await escalate(app, LEADER, action="approve", id=1)).startswith(
            "error: "
        )
        assert [card.held for card in cards(app)] == [True]

        assert "#1" in await escalate(app, LEADER, id=1)
        again = await escalate(app, LEADER, id=1)
        assert again.startswith("error: ") and "no longer held" in again
        assert [card.id for card in cards(app)] == [1]


@pytest.mark.parametrize("why", ["floor", "always_ask", "auto-mode-off"])
async def test_a_call_that_always_needs_the_owner_skips_the_leader(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    ask = ("write_file",) if why == "always_ask" else ()
    path = Path("config.yaml") if why == "floor" else None
    async with tripping(
        tmp_path, sock_path, monkeypatch, path=path, gate_always_ask=ask
    ) as box:
        if why == "auto-mode-off":
            await on_web(box.app, "/auto-mode-this-session off")
        await box.wake()
        [card] = cards(box.app)
        assert not card.held and card.shown_in == LEADER
        assert await box.app.store.unread_threads() == []
        assert await mail_in(box.app, LEADER) == []


async def test_the_leaders_own_tripped_call_cards_the_owner(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        box.provider.route(LEADER_CHAT, [write(box.target), text_turn("asked")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        [card] = cards(box.app)
        assert not card.held and card.shown_in == LEADER
        assert LEAK in card.question
        [result] = await tool_results(box.app, LEADER)
        assert result.startswith("waiting for owner approval (#1)")


async def test_a_held_call_expires_and_both_are_told(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        broker = box.app.dispatcher._approvals
        assert broker is not None
        broker._expiry = 0.05
        await box.wake()

        async def leader_heard() -> bool:
            mail = await mail_in(box.app, LEADER)
            return any("#1 by web:a expired" in str(m["content"]) for m in mail)

        await eventually(leader_heard)
        await eventually(lambda: told(box))
        [outcome] = await results(box.app, MEMBER)
        assert outcome.startswith("expired #1") and "did not run" in outcome
        assert cards(box.app) == [] and not box.target.exists()
        assert (await escalate(box.app, LEADER, id=1)).startswith("error: ")


@pytest.mark.parametrize(
    "change", ["/squad remove site a", "/squad delete site", "/squad leader site a"]
)
async def test_a_member_that_leaves_gets_its_held_call_as_a_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        await hold(box)
        own = box.app.hub.listen(MEMBER)
        await on_web(box.app, change, "web:main")
        frames = [own.get_nowait() for _ in range(own.qsize())]
        [shown] = [f for f in frames if f["type"] == "approval"]
        assert shown["question"].startswith("approve tool call write_file(")
        [card] = cards(box.app)
        assert not card.held and card.shown_in == MEMBER
        assert (await escalate(box.app, LEADER, id=1)).startswith("error: ")
        await yes(box, MEMBER)
        assert box.target.read_text() == "x"


async def test_a_new_leader_takes_over_the_held_call(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        app = box.app
        await app.store.ensure_session("web:b", "web")
        await on_web(app, "/squad add site b", "web:main")
        await hold(box)
        await on_web(app, "/squad leader site b", "web:main")

        async def heard() -> bool:
            mail = await mail_in(app, "web:b")
            return any(NOTICED in str(m["content"]) for m in mail)

        await eventually(heard)
        assert (await escalate(app, LEADER, id=1)).startswith("error: ")
        assert "error" not in await escalate(app, "web:b", id=1)
        assert [card.shown_in for card in cards(app)] == ["web:b"]


async def test_a_members_subagents_call_is_held_for_the_leader_too(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    async with tripping(
        tmp_path,
        sock_path,
        monkeypatch,
        agents_dir=agents,
        gate_approved=("spawn_agent",),
    ) as box:
        box.provider.route(SUB_PROMPT, [write(box.target), text_turn("sub done")])
        box.provider.route("SPAWN-GO", [spawn(), *(text_turn("ok") for _ in range(4))])
        await box.app.dispatcher.handle(Message("web", SYSTEM, MEMBER, "SPAWN-GO"))
        await box.ticks.wait(LEADER)
        [card] = cards(box.app)
        assert card.held and card.thread_key == MEMBER
        assert "error" not in await escalate(box.app, LEADER, id=1)
        await yes(box)
        assert box.target.read_text() == "x"


async def test_a_held_call_open_at_a_restart_is_told_once_to_both_sides(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tripping(tmp_path, sock_path, monkeypatch) as box:
        await hold(box)
        app = box.app
        # The boot's steps for a card the last process left open (see amain).
        dropped = await app.open_cards.left_open()
        assert [card.id for card in dropped] == [1]
        await tell_dropped(
            dropped,
            ledger=app.open_cards,
            cards=app.cards,
            channel=app.store.channel,
            deliver=app.dispatcher.deliver_outcome,
        )

        member = await app.store.load(MEMBER)
        assert sum("restarted #1" in str(m["content"]) for m in member) == 1
        leader_mail = [str(m["content"]) for m in await mail_in(app, LEADER)]
        assert any("did not run" in text and "#1" in text for text in leader_mail)
        assert await app.open_cards.left_open() == []
        assert not box.target.exists()


async def test_a_compacted_leader_still_leads_and_can_answer_its_held_call(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The leader's route is keyed on NOTICED in its context. The summary must
    # carry it too, or the compacted leader's turns fall to the member's script.
    send = tool_turn("send_msg", {"to": MEMBER, "text": ASK})
    leader = [
        text_turn("noted"),
        send,
        text_turn("sent"),
        text_turn(f"the note: {NOTICED}"),
        send,
        text_turn("sent"),
    ]
    async with tripping(tmp_path, sock_path, monkeypatch, leader) as box:
        await hold(box)

        async def delivered(count: int) -> bool:
            return len(await mail_in(box.app, MEMBER)) == count

        # Mail lands when the member's own turn takes it, so wait for that.
        await box.app.dispatcher.handle(owner("web", LEADER, "status?"))
        await eventually(lambda: delivered(1))
        assert "compacted" in await on_web(box.app, "/compact", LEADER)

        # Still the lead: its message to a member is stored as from the lead.
        await box.app.dispatcher.handle(owner("web", LEADER, "send it"))
        await eventually(lambda: delivered(2))
        after = await mail_in(box.app, MEMBER)
        assert [m[SENDER_KEY] for m in after] == ["lead", "lead"]

        # The held call it heard of before the compaction is still its to decide.
        assert "asked the owner to approve #1" in await escalate(
            box.app, LEADER, **ASKED
        )
        await yes(box)
        assert box.target.read_text() == "x"
