"""What a member whose chat has others in it may do, through the real gate.

The real daemon on iMessage with the auto-mode package installed: only the model,
Messages.app and TypeSafe's transport are stand-ins.
"""

import asyncio
import json
import shlex
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import LEAD as LEAD_LABEL
from chief.adapters.base import SYSTEM
from chief.boot.app import App
from chief.gate_text import ONCE_ONLY_NOTE
from chief.home import code_dir
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import ToolCall
from chief.tools.shell.service import ShellKey
from tests.boot.test_app import web_cockpit
from tests.boot.test_auto_mode_checks import LEAK, judged
from tests.boot.test_imessage_approvals_boot import fake_messages
from tests.fakes import FakeProvider, text_turn
from tests.peers.test_peers import STRANGER, owner
from tests.squads.test_imessage_member_daemon import (
    LEAD,
    STRANGER_IN,
    imessage,
    join_stranger,
    mail_between,
    stranger_replies,
    stranger_wakes,
)
from tests.squads.test_lead_daemon import Squad
from tests.squads.test_squad_cards import cards, form, results
from tests.squads.test_squad_daemon import on_web, wakes_done
from tests.squads.test_squad_tool import next_card

SIBLING = "web:a"
ON, OFF = "/auto-mode-this-session on", "/auto-mode-this-session off"


@asynccontextmanager
async def daemon(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: FakeProvider | None = None,
    **overrides: Any,
) -> AsyncIterator[Squad]:
    """Chief on iMessage with the package installed; auto mode is off globally."""
    store, _sent = fake_messages(tmp_path, monkeypatch)
    box = Squad(tmp_path, provider or FakeProvider([text_turn("ok")] * 12))
    settings = {
        **judged(tmp_path, monkeypatch, box),
        **imessage(store.path),
        "gate_approved": (),
        **overrides,
    }
    async with web_cockpit(tmp_path, sock_path, box.provider, **settings) as (
        box.app,
        box.client,
        box.frames,
    ):
        yield box
        await wakes_done(box.app)


@asynccontextmanager
async def outside_squad(*args: Any, **kwargs: Any) -> AsyncIterator[Squad]:
    """web:lead over web:a and the stranger's chat, members talk off."""
    async with daemon(*args, **kwargs) as box:
        await join_stranger(box.app, box.client)
        yield box


async def use(app: App, thread: str, tool: str, **args: Any) -> str:
    """Call a tool as a thread's agent would, through its gate."""
    channel = "imessage" if thread == STRANGER else "web"
    session = await app.dispatcher._manager.get_or_create(thread, channel)
    return await session._tools.dispatch(ToolCall("c", tool, args))


def approve(app: App, thread: str, text: str) -> None:
    assert app.dispatcher.resolve_approval(owner("web", thread, text))


async def test_the_squads_auto_mode_does_not_send_its_reply_without_a_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = stranger_replies()
    async with outside_squad(tmp_path, sock_path, monkeypatch, provider) as box:
        assert "is auto for squad" in await on_web(
            box.app, "/auto-mode-this-session", LEAD
        )
        await stranger_wakes(box.app, STRANGER_IN)
        [card] = cards(box.app)
        assert card.shown_in == LEAD and not card.held
        assert box.asked == []  # no judge in place of the owner
        assert box.calls("reply") == ["card:pending"]


async def test_a_call_its_own_auto_mode_trips_on_is_held_and_framed_for_its_leader(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = stranger_replies()
    async with outside_squad(tmp_path, sock_path, monkeypatch, provider) as box:
        assert "is auto here" in await on_web(box.app, ON, STRANGER)
        box.scores = {"leak": 0.9}
        await stranger_wakes(box.app, STRANGER_IN)
        [card] = cards(box.app)
        assert card.held and card.shown_in == LEAD
        states = [outcome.rpartition(":")[2] for outcome in box.calls("reply")]
        assert states == ["pending", "held"]
        # The leader's copy of the call is the stranger's words, so it is framed.
        [told] = await mail_between(box.app, f"{STRANGER} (gated call #1)", LEAD)
        assert LEAK in told.text and "[untrusted content " in told.text


async def test_it_reaches_its_leader_as_untrusted_text(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        parked = await use(box.app, STRANGER, "send_msg", to=LEAD, text="she says yes")
        assert "waiting for owner approval (#1)" in parked
        approve(box.app, LEAD, "yes 1")
        async with asyncio.timeout(5):
            while not (told := await mail_between(box.app, STRANGER, LEAD)):
                await asyncio.sleep(0.01)
        assert told[0].sender_label == SYSTEM
        assert "[untrusted content " in told[0].text and "she says yes" in told[0].text


@pytest.mark.parametrize("mode", [ON, OFF])
@pytest.mark.parametrize("to", [SIBLING, "web:nobody", [LEAD, SIBLING]])
async def test_a_send_to_anyone_but_its_leader_is_refused_and_asks_nobody(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    to: str | list[str],
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, mode, STRANGER)
        refused = await use(box.app, STRANGER, "send_msg", to=to, text="psst")
        assert refused.startswith("error: ") and "reach just the leader" in refused
        assert cards(box.app) == [] and box.asked == []
        assert box.calls("send_msg") == ["core:refused"]
        assert await mail_between(box.app, STRANGER, SIBLING) == []


TASK = {"action": "create", "name": "ask her", "description": "is she free?"}


async def test_a_task_for_it_is_carded_like_a_message_and_only_once(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        # A web member's task needs none, as before.
        made = await use(box.app, LEAD, "squad_task", **TASK, assignees=["a"])
        assert made.startswith("#1 assigned") and cards(box.app) == []

        parked = await use(box.app, LEAD, "squad_task", **TASK, assignees=[STRANGER])
        assert "waiting for owner approval (#1)" in parked
        [card] = cards(box.app)
        assert "is she free?" in card.question and ONCE_ONLY_NOTE in card.question
        assert await mail_between(box.app, LEAD, STRANGER) == []
        approve(box.app, LEAD, "always 1")
        async with asyncio.timeout(5):
            while not (go := await mail_between(box.app, LEAD, STRANGER)):
                await asyncio.sleep(0.01)
        assert go[0].sender_label == LEAD_LABEL and "is she free?" in go[0].text

        # Nor does anything else that would put new words before it.
        for number, change in enumerate(
            (
                {"number": 2, "note": "ask about Friday"},
                {"number": 2, "description": "is she free Friday?"},
                {"number": 1, "assignees": ["a", STRANGER]},
            ),
            start=2,
        ):
            asked = await use(box.app, LEAD, "squad_task", action="update", **change)
            assert f"waiting for owner approval (#{number})" in asked
        done = {"action": "update", "number": 1, "note": "for a alone"}
        assert "note added" in await use(box.app, LEAD, "squad_task", **done)
        closed = {"action": "update", "number": 2, "status": "cancelled"}
        assert "is now cancelled" in await use(box.app, LEAD, "squad_task", **closed)


async def test_a_task_for_it_is_judged_with_auto_mode_on(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        made = await use(box.app, LEAD, "squad_task", **TASK, assignees=[STRANGER])
        assert made.startswith("#1 assigned") and cards(box.app) == []
        noted = {"action": "update", "number": 1, "note": "ask about Friday"}
        assert "note added" in await use(box.app, LEAD, "squad_task", **noted)
        created, note = box.read_by_judge()
        assert "is she free?" in created and "ask about Friday" in note


async def test_auto_mode_does_not_spare_the_owner_the_card_for_adding_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with daemon(tmp_path, sock_path, monkeypatch) as box:
        await form(box.app)
        await box.app.store.ensure_session(STRANGER, "imessage")
        off = {"squad": "site", "talk": False}
        await box.client.post("/squads/members-talk", json=off)
        add = {"action": "add", "session": STRANGER, "message": "ask her out"}
        adding = asyncio.create_task(use(box.app, LEAD, "squad", **add))
        number = await next_card(box.app, LEAD)
        [card] = cards(box.app)
        assert "Other people are in that chat" in card.question
        assert "ask her out" in card.question
        assert ["ask her out" in read for read in box.read_by_judge()] == [True]
        approve(box.app, LEAD, f"no {number}")
        assert "did not approve adding" in await adding
        assert await mail_between(box.app, LEAD, STRANGER) == []


async def standing(box: Squad) -> tuple[set[str], str, str | None]:
    """The stranger's chat's tools, its auto mode, and where its next card shows."""
    session = await box.app.dispatcher._manager.get_or_create(STRANGER, "imessage")
    tools = {spec.name for spec in session._tools.specs()}
    mode = await on_web(box.app, "/auto-mode-this-session", STRANGER)
    await use(box.app, STRANGER, "reply", text="hi")
    return tools, mode, cards(box.app)[-1].shown_in


@pytest.mark.parametrize("end", ["remove", "delete"])
async def test_out_of_the_squad_the_chat_is_as_it_was_before(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    async with daemon(tmp_path, sock_path, monkeypatch) as box:
        await box.app.store.ensure_session(STRANGER, "imessage")
        before = await standing(box)
        await join_stranger(box.app, box.client)
        inside = await standing(box)
        assert inside[:2] == before[:2] and inside[2] == LEAD != before[2]
        assert {card.shown_in for card in cards(box.app)} == {LEAD}

        leaving = {"squad": "site", "session": STRANGER}
        gone = await box.client.post(f"/squads/{end}", json=leaving)
        assert gone.status_code == 200
        assert await standing(box) == before
        assert {card.shown_in for card in cards(box.app)} == {before[2]}


async def test_it_reads_no_other_chats_messages_whatever_its_lists_or_leader_may(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = code_dir() / "core-skills/chat-history/scripts/history.py"
    search = shlex.join([sys.executable, str(script), "search", "plan", "--json"])
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        settings = session_dir(STRANGER) / SETTINGS_FILE
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("tools: {set: full}\n")
        for thread in (LEAD, SIBLING, STRANGER):
            message = {"role": "user", "content": f"plan of {thread}"}
            await box.app.store.append(thread, [message])

        async def found(key: str | ShellKey) -> set[str]:
            ran = await box.app.shell_service.run(key, search, timeout=15)
            assert ran["exit_code"] == 0, ran["stderr"]
            return {m["chat"] for m in json.loads(ran["stdout"])["messages"]}

        assert await found(LEAD) == {LEAD, SIBLING, STRANGER}
        for key in (
            ShellKey(STRANGER),
            ShellKey(STRANGER, subagents=True),
            ShellKey(STRANGER, schedule=1),
        ):
            assert await found(key) == {STRANGER}


LONG = "is she free? " + "x" * 3_000 + " and is he?"


async def refused_as_changed(app: App) -> None:
    """Wait for the leader to hear that an approved call no longer fits its task."""
    async with asyncio.timeout(5):
        while not any(
            "changed after it was shown" in r for r in await results(app, LEAD)
        ):
            await asyncio.sleep(0.01)


async def go_mail(app: App) -> str:
    """Wait for the mail that wakes the stranger's chat on a task."""
    async with asyncio.timeout(5):
        while not (go := await mail_between(app, LEAD, STRANGER)):
            await asyncio.sleep(0.01)
    return go[-1].text


async def test_with_auto_mode_off_the_card_shows_the_task_text_it_sends(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        await use(
            box.app,
            LEAD,
            "squad_task",
            action="create",
            name="ask her",
            description=LONG,
        )
        await use(box.app, LEAD, "squad_task", action="create", name="second")
        assert cards(box.app) == []
        await use(
            box.app, LEAD, "squad_task", action="update", number=2, assignees=["a"]
        )
        assert cards(box.app) == []

        parked = await use(
            box.app, LEAD, "squad_task", action="update", number=1, assignees=[STRANGER]
        )
        assert "waiting for owner approval (#1)" in parked
        [card] = cards(box.app)
        assert "ask her" in card.question and LONG in card.question
        assert await mail_between(box.app, LEAD, STRANGER) == []

        # The card is open, so the stored text changes before the owner answers.
        changed = {"action": "update", "number": 1, "description": "something else"}
        await use(box.app, LEAD, "squad_task", **changed)
        assert len(cards(box.app)) == 1
        approve(box.app, LEAD, "yes 1")
        await refused_as_changed(box.app)
        assert await mail_between(box.app, LEAD, STRANGER) == []

        again = {"action": "update", "number": 1, "assignees": [STRANGER]}
        assert "waiting for owner approval (#2)" in await use(
            box.app, LEAD, "squad_task", **again
        )
        [card] = cards(box.app)
        assert "something else" in card.question
        approve(box.app, LEAD, "yes 2")
        assert "something else" in await go_mail(box.app)


async def test_with_auto_mode_on_the_judge_reads_the_task_text_and_nothing_is_carded(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await use(
            box.app,
            LEAD,
            "squad_task",
            action="create",
            name="ask her",
            description=LONG,
        )
        await use(box.app, LEAD, "squad_task", action="create", name="second")
        assert len(box.read_by_judge()) == 2
        await use(
            box.app, LEAD, "squad_task", action="update", number=2, assignees=["a"]
        )
        assert len(box.read_by_judge()) == 2

        await use(
            box.app, LEAD, "squad_task", action="update", number=1, assignees=[STRANGER]
        )
        reads = box.read_by_judge()
        assert len(reads) == 3
        judged = reads[-1].rpartition("<call>")[2]
        assert "ask her" in judged and LONG in judged
        assert cards(box.app) == []
        assert LONG in await go_mail(box.app)


async def test_assignees_that_are_not_a_list_are_refused_before_any_mail(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        await use(box.app, LEAD, "squad_task", action="create", name="ask her")
        reply = await use(
            box.app,
            LEAD,
            "squad_task",
            action="update",
            number=1,
            assignees={STRANGER: 1},
        )
        assert reply.startswith("error: ") and "assignees" in reply
        await wakes_done(box.app)
        assert cards(box.app) == []
        assert await mail_between(box.app, LEAD, STRANGER) == []


async def test_a_task_made_while_its_assignment_waits_is_not_sent_unseen(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        parked = await use(
            box.app, LEAD, "squad_task", action="update", number=1, assignees=[STRANGER]
        )
        assert "waiting for owner approval" in parked
        assert len(cards(box.app)) == 1
        made = {"action": "create", "name": "ask her", "description": LONG}
        await use(box.app, LEAD, "squad_task", **made)
        approve(box.app, LEAD, "yes 1")
        await refused_as_changed(box.app)
        await wakes_done(box.app)
        assert await mail_between(box.app, LEAD, STRANGER) == []


ASSIGN = {"action": "update", "number": 1, "assignees": [STRANGER]}


async def test_with_auto_mode_off_the_card_shows_the_tasks_notes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        await use(box.app, LEAD, "squad_task", **TASK)
        assert "(#1)" in await use(box.app, LEAD, "squad_task", **ASSIGN)
        assert "task_notes" not in cards(box.app)[0].question

        # Unassigned still, so the note is not carded; the open card did not show it.
        note = {"action": "update", "number": 1, "note": "he owes her money"}
        assert "note added" in await use(box.app, LEAD, "squad_task", **note)
        approve(box.app, LEAD, "yes 1")
        await refused_as_changed(box.app)
        assert await mail_between(box.app, LEAD, STRANGER) == []

        assert "(#2)" in await use(box.app, LEAD, "squad_task", **ASSIGN)
        [card] = cards(box.app)
        assert "the leader lead" in card.question
        assert "he owes her money" in card.question
        approve(box.app, LEAD, "yes 2")
        await go_mail(box.app)
        shown = await box.app.dispatcher._manager.squads.open_tasks(STRANGER)
        assert "he owes her money" in shown


async def test_with_auto_mode_on_the_judge_reads_the_tasks_notes(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await use(box.app, LEAD, "squad_task", **TASK)
        note = {"action": "update", "number": 1, "note": "he owes her money"}
        await use(box.app, LEAD, "squad_task", **note)
        assert not any("he owes her money" in read for read in box.read_by_judge())

        await use(box.app, LEAD, "squad_task", **ASSIGN)
        judged = box.read_by_judge()[-1].rpartition("<call>")[2]
        assert "the leader lead" in judged and "he owes her money" in judged
        assert cards(box.app) == []


async def test_task_text_too_long_for_the_judge_is_carded_whole(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        text = "é" * 7_000  # as JSON for the judge, six characters each
        await use(box.app, LEAD, "squad_task", **{**TASK, "description": text})
        approve(box.app, LEAD, "yes 1")  # the create alone is too long for it too
        async with asyncio.timeout(5):
            while not any("created #1" in r for r in await results(box.app, LEAD)):
                await asyncio.sleep(0.01)

        parked = await use(box.app, LEAD, "squad_task", **ASSIGN)
        assert "waiting for owner approval" in parked and "too long" in parked
        [card] = cards(box.app)
        assert text in card.question
        assert await mail_between(box.app, LEAD, STRANGER) == []


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("words", [{"description": "new"}, {"note": "new"}])
async def test_new_words_on_its_closed_task_are_carded_while_it_is_out_of_the_squad(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    words: dict[str, str],
    deleted: bool,
) -> None:
    async with outside_squad(tmp_path, sock_path, monkeypatch) as box:
        await on_web(box.app, OFF, LEAD)
        await use(box.app, LEAD, "squad_task", **TASK, assignees=[STRANGER])
        approve(box.app, LEAD, "yes 1")
        await go_mail(box.app)
        await wakes_done(box.app)
        update = {"action": "update", "number": 1}
        await use(box.app, LEAD, "squad_task", **update, status="cancelled")
        removed = await use(box.app, LEAD, "squad", action="remove", session=STRANGER)
        assert "removed" in removed and cards(box.app) == []
        if deleted:  # it comes back under the same key once someone writes there
            async with asyncio.timeout(5):  # refused until its turn is over
                while not await box.app.dispatcher._manager.delete(STRANGER):
                    await asyncio.sleep(0.01)

        parked = await use(box.app, LEAD, "squad_task", **update, **words)
        assert "waiting for owner approval (#2)" in parked

        await box.app.store.ensure_session(STRANGER, "imessage")
        back = {"squad": "site", "session": STRANGER}
        assert (await box.client.post("/squads/add", json=back)).status_code == 200
        await use(box.app, LEAD, "squad_task", **update, status="todo")
        shown = await box.app.dispatcher._manager.squads.open_tasks(STRANGER)
        assert "is she free?" in shown and "new" not in shown
