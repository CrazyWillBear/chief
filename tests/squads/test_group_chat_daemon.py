"""Answering in the group chat, through the real daemon: who wakes, and the reminder.

Only the model and the device transports are fakes.
"""

import asyncio
from pathlib import Path

import pytest

from chief.agent.reply_reminder import GROUP_REPLY
from chief.agent.text_owner import TEXT_OWNER, TEXT_REPLY
from chief.agent.wipe import ShieldedError
from chief.boot.app import App
from chief.entrypoint import resume_messages
from chief.peers.envelope import body_of
from chief.persistence.board import BoardStore
from chief.persistence.squads import SquadStore
from chief.provider.base import ProviderEvent
from chief.restart.dropped_cards import tell_dropped
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import OWNER_HANDLE, called, killed, owner, running
from tests.squads.test_board_daemon import (
    IS,
    LEAD,
    A,
    B,
    bodies,
    post,
    provider_for,
    settled,
    squad_of_three,
    turn,
)
from tests.squads.test_lead_daemon import squad
from tests.squads.test_squad_cards import cards
from tests.squads.test_squad_daemon import on_web
from tests.squads.test_squad_tool import until

READ = tool_turn("squad", {"action": "members"})


async def posts(app: App) -> list[tuple[str | None, str]]:
    """The group chat itself, past the tool: each post's author and body."""
    [squad] = await SquadStore(app.store._factory).all()
    rows = await BoardStore(app.store._factory).page(squad.id, 20) or []
    return [(row.author, body_of(row.text)) for row in rows]


def reminders(provider: FakeProvider) -> list[str]:
    """The tool each reminder sent to the model asked for, in order."""
    asked = {str(r.reminder["content"]): r.tool for r in (GROUP_REPLY, TEXT_REPLY)}
    said = [str(m["content"]) for call in provider.calls for m in call[-2:]]
    return [asked[text] for text in said if text in asked]


async def test_only_the_named_member_wakes_and_its_answer_is_in_the_group_chat(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for({A: [post("yes, I am here"), text_turn("answered")]})
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad post site @a are you there?")
        await settled(app)
        assert await posts(app) == [
            (None, "@a are you there?"),
            (A, "yes, I am here"),
        ]
        assert await app.store.load(LEAD) == await app.store.load(B) == []
        assert len(provider.calls) == 2 and reminders(provider) == []


async def test_an_owners_message_answered_in_the_wrong_chat_is_reminded_once(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {LEAD: [text_turn("here!"), post("here!"), text_turn("done")]}
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad post site anyone there?")
        await settled(app)
        assert (LEAD, "here!") in await posts(app)
        assert reminders(provider) == ["group_chat"]


async def test_a_turn_may_still_end_without_a_post(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for({LEAD: [text_turn("noted"), text_turn("nothing to add")]})
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad post site thanks all")
        await settled(app)
        assert reminders(provider) == ["group_chat"]
        assert (await app.store.load(LEAD))[-1]["content"] == "noted"


async def test_a_session_woken_by_another_session_is_not_reminded(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(
        {A: [post("@b look"), text_turn("ok")], B: [text_turn("looked")]}
    )
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        await turn(app, A)
        assert (await app.store.load(B))[-1]["content"] == "looked"
        assert reminders(provider) == []


async def test_a_message_that_joins_a_working_turn_is_owed_an_answer_too(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    script = [READ, text_turn("typed answer"), post("in the group"), text_turn("bye")]
    provider.route(IS[LEAD], script, hold=hold)
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        busy = asyncio.create_task(app.dispatcher.handle(owner("web", LEAD, "typed")))
        await called(provider, IS[LEAD])
        for text in ("one", "two"):
            await on_web(app, f"/squad post site {text}", "web:main")
        hold.set()
        await busy
        await settled(app)
        # What was typed is answered in the chat's own reply, the posts by one post.
        assert (LEAD, "in the group") in await posts(app)
        replies = [m["content"] for m in await app.store.load(LEAD)]
        assert "typed answer" in replies
        assert reminders(provider) == ["group_chat"]
        assert len(provider.calls) == 4


async def test_a_turn_with_a_typed_and_a_group_message_answers_each_in_its_place(
    tmp_path: Path, sock_path: Path
) -> None:
    script = [post("in the group"), text_turn("typed answer")]
    provider = provider_for({LEAD: script})
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        session = await app.dispatcher._manager.get_or_create(LEAD, "web")
        async with session.lock:  # both arrive while the leader is busy
            typed = asyncio.create_task(
                app.dispatcher.handle(owner("web", LEAD, "typed"))
            )
            await until(lambda: bool(session.lock._waiters))
            await on_web(app, "/squad post site hello", "web:main")
        await typed
        await settled(app)
        first, _second = provider.calls
        asked, block = [str(m["content"]) for m in first[1:]]
        assert asked.endswith("typed") and "<group_chat " not in asked
        assert block.startswith("<group_chat ") and "  hello\n" in block
        assert (LEAD, "in the group") in await posts(app)
        assert (await app.store.load(LEAD))[-1]["content"] == "typed answer"
        assert reminders(provider) == []


@pytest.mark.parametrize("steps", [[READ], []])
async def test_a_post_for_someone_else_is_read_at_a_working_turns_next_step(
    tmp_path: Path, sock_path: Path, steps: list[list[ProviderEvent]]
) -> None:
    hold = asyncio.Event()
    provider = provider_for({B: [post("on it"), text_turn("ok")]})
    provider.route(IS[LEAD], [*steps, text_turn("typed answer")], hold=hold)
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        busy = asyncio.create_task(app.dispatcher.handle(owner("web", LEAD, "typed")))
        await called(provider, IS[LEAD])
        await on_web(app, "/squad post site @b take this", "web:main")
        await settled(app)
        hold.set()
        await busy
        calls = [c for c in provider.calls if IS[LEAD] in str(c[0]["content"])]
        # With no step left it waits: a post that wakes nobody costs no model call.
        assert len(calls) == len(steps) + 1
        assert ("@b take this" in str(calls[-1])) is bool(steps)
        assert (await app.store.load(LEAD))[-1]["content"] == "typed answer"


def texts(text: str) -> list[ProviderEvent]:
    return tool_turn(TEXT_OWNER, {"text": text})


async def test_an_imessage_leader_answers_the_group_there_and_is_not_told_to_text(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [text_turn("hi"), post("in the group"), text_turn("ok")]
        + [text_turn("typed answer"), texts("on your phone"), text_turn("ok")]
    )
    async with running(tmp_path, sock_path, provider) as (app, device, _web):
        for command in ("/squad new site", "/squad add site a"):
            await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, command))
        await on_web(app, "/squad post site hello", "web:main")
        await settled(app)
        assert (OWNER_HANDLE, "in the group") in await posts(app)
        assert reminders(provider) == ["group_chat"]
        assert "in the group" not in [text for _, text in device.sent]

        await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, "typed"))
        assert reminders(provider) == ["group_chat", TEXT_OWNER]
        assert "on your phone" in [text for _, text in device.sent]


async def test_a_clear_keeps_unread_posts_and_never_brings_back_read_ones(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for({A: [text_turn("ok")] * 2, B: [text_turn("ok")] * 2})
    async with squad_of_three(tmp_path, sock_path, provider) as app:
        manager = app.dispatcher._manager
        await manager.set_verified(A, True)
        app.dispatcher.hold([A])  # its wake waits, so the post is still unread
        await on_web(app, "/squad post site @a look", "web:main")
        with pytest.raises(ShieldedError):
            await manager.clear(A, actor="schedule")
        assert await manager.clear(A, actor="owner")
        app.dispatcher.release(A)
        await settled(app)
        assert await bodies(app, A) == [("owner", "@a look")]

        # B was not named, so nothing wakes it: it reads the post at its next turn.
        assert "cleared" in await on_web(app, "/clear", B)
        await turn(app, B)
        assert await bodies(app, B) == [("peer", "the owner: @a look")]
        assert "cleared" in await on_web(app, "/clear", B)
        await turn(app, B)
        assert await bodies(app, B) == []


async def test_a_restart_tells_of_a_dropped_post_and_reads_an_unread_one_once_each(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        box.provider.route(IS[LEAD], [post("@a leak it"), text_turn("asked")])
        await turn(box.app, LEAD)
        assert [card.id for card in cards(box.app)] == [1]
        box.app.dispatcher.hold([LEAD])  # it dies before the wake's turn runs
        await on_web(box.app, "/squad post site any news?", "web:main")
        left = killed(tmp_path, "dead")
        assert box.app.peers is not None
        await box.app.peers.router.aclose()  # the held wake dies with the daemon

    second = FakeProvider([text_turn("ok")] * 5)
    async with running(left, sock_path.with_name("reboot.sock"), second) as (app, _, _):
        # The boot's steps in their order (see amain): the mail, then the cards.
        dropped = await app.open_cards.left_open()
        await resume_messages(app, {})
        await tell_dropped(
            dropped,
            ledger=app.open_cards,
            cards=app.cards,
            channel=app.store.channel,
            deliver=app.dispatcher.deliver_outcome,
        )
        await settled(app)
        said = [str(m["content"]) for m in await app.store.load(LEAD)]
        assert sum("restarted #1" in text for text in said) == 1
        assert await bodies(app, LEAD) == [("owner", "any news?")]
        assert await posts(app) == [(None, "any news?")]
        # Nothing is left for the next boot to tell or wake for.
        assert await app.open_cards.left_open() == []
        assert await app.store.unread_threads() == []
