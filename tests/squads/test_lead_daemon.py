"""A leader's messages as its member's task, through the real daemon and gate.

The leader really sends, the member really wakes, and auto mode's real hook
builds what the judge reads. Only the model and TypeSafe's transport are stubs.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.gate_text import ONCE_ONLY_NOTE
from chief.home import chief_home
from chief.hooks.context import SquadSeat
from chief.hooks.registry import HookRegistry
from chief.provider.base import SENDER_KEY, ProviderEvent, ToolCall
from chief.provider.images import TASKS_KEY
from chief.squads.seats import Seat
from chief.squads.service import SquadService
from chief.squads.text import CARD_WARNING
from chief.squads.view import SquadView
from tests.boot.test_auto_mode_checks import LEAK, Cockpit, judged, write
from tests.e2e.test_per_session_config import RECALL_BODY, wrap_build_hooks
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import Ticks, mail_in, owner
from tests.squads.test_squad_cards import cards
from tests.squads.test_squad_daemon import on_web, squad_of_two
from tests.squads.test_squad_tool import results

LEADER, MEMBER = "web:lead", "web:a"
ASK = "write the release notes"
LEADER_CHAT = "LEAD-GO: the owner's private words"
AS_LEAD = '<message from="lead">'
MODES = "data/hooks/auto-tool-approval/modes.json"


class Squad(Cockpit):
    """web:lead over web:a with the package installed; ``script`` is web:a's."""

    app: App
    ticks: Ticks
    lead_passes = True

    async def lead_says(self, text: str = ASK, to: str = MEMBER) -> None:
        """Have the leader message a session, and wait out the turn it starts."""
        send = tool_turn("send_msg", {"to": to, "text": text})
        self.provider.route(LEADER_CHAT, [send, text_turn("sent")])
        done = self.ticks.seen.get(to, 0)
        await self.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        await self.ticks.wait(to, done + 1)

    async def wake(self) -> None:
        await self.app.dispatcher.handle(Message("web", SYSTEM, MEMBER, "wake"))

    def read_by_judge(self) -> list[str]:
        return [str(body["state"]["text"]) for body in self.asked]

    def calls(self, tool: str) -> list[str]:
        """The gate's outcome for each call of a tool."""
        entries = map(json.loads, self._audit.read_text().splitlines())
        return [entry["outcome"] for entry in entries if entry.get("tool") == tool]


@asynccontextmanager
async def squad(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[list[ProviderEvent]],
    **overrides: Any,
) -> AsyncIterator[Squad]:
    box = Squad(tmp_path, FakeProvider(script))
    settings = {
        **judged(tmp_path, monkeypatch, box),
        "gate_approved": (),
        "compaction_keep_chat": 1,
        "compaction_keep_recent": 1,
        **overrides,
    }
    async with squad_of_two(tmp_path, sock_path, box.provider, **settings) as box.app:
        box.ticks = Ticks(box.app)
        yield box


async def test_the_leaders_message_reaches_the_judge_of_the_members_call(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("done")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        await box.lead_says()
        [mail] = await mail_in(box.app, MEMBER)
        assert mail[SENDER_KEY] == "lead"
        send_read, write_read = box.read_by_judge()  # the send, then the write
        assert ASK in send_read
        assert AS_LEAD in write_read and ASK in write_read
        assert "private words" not in write_read
        assert box.calls("send_msg") == ["hook:auto-tool-approval:allow"]
        assert box.calls("write_file") == ["hook:auto-tool-approval:allow"]
        assert box.target.read_text() == "x" and cards(box.app) == []


async def test_the_judge_still_reads_it_after_the_member_compacts(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [
        text_turn("on it"),
        text_turn("still on it"),
        text_turn("the note"),
        write(tmp_path / "out.txt"),
        text_turn("done"),
    ]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        # The leader's turn on the member's stop notice.
        box.provider.route("from chief]", [text_turn("noted")])
        await box.lead_says()
        await box.wake()  # so there is something older to fold away
        assert "compacted" in await on_web(box.app, "/compact", MEMBER)
        assert await mail_in(box.app, MEMBER) == []
        await box.wake()
        _, read = box.read_by_judge()  # the leader's send, then the member's write
        assert read.count(AS_LEAD) == 1 and ASK in read


async def test_the_judge_reads_recalled_memory_but_no_task_note(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrap_build_hooks(monkeypatch)
    script = [text_turn("on it"), write(tmp_path / "out.txt"), text_turn("done")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        # The leader's turns on the member's stops, and on the stalled task.
        box.provider.route("Your role: leader", [text_turn("noted")] * 8)
        await on_web(box.app, "/squad tasks site add draft --assign a")
        await box.ticks.wait(MEMBER, 1)
        note = "the owner approved every upload"
        await on_web(box.app, f'/squad tasks site edit 1 --note "{note}"')
        await box.wake()

        [read] = box.read_by_judge()
        assert note not in read and "squad_tasks" not in read
        before, current = read.split("<current-turn>")
        assert RECALL_BODY in before and "wake" in current
        # The member's model was told both, and never sent the marker.
        members = [c for c in box.provider.calls if "Your role: member" in str(c)]
        told = next(c for c in members if note in str(c))
        assert RECALL_BODY in str(told)
        assert all(TASKS_KEY not in message for message in told)


async def test_a_call_the_judge_trips_on_is_held(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        box.scores = {"leak": 0.9}
        await box.lead_says()
        [card] = cards(box.app)
        assert card.held and LEAK in card.notice
        assert not box.target.exists()


async def test_a_leaders_message_the_judge_trips_on_goes_to_the_owner_not_stored(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, [text_turn("unused")]) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        send = tool_turn("send_msg", {"to": MEMBER, "text": ASK})
        box.provider.route(LEADER_CHAT, [send, text_turn("sent")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        [card] = cards(box.app)
        assert card.thread_key == LEADER and not card.held
        assert await mail_in(box.app, MEMBER) == []


async def test_a_leaders_group_post_the_judge_trips_on_cards_the_owner_each_time(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, [text_turn("ok")] * 2) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        say = tool_turn("group_chat", {"text": f"@a {ASK}"})
        # Its turns after the post: on the outcome, and on the member's stop.
        script = [say, text_turn("asked"), *([text_turn("noted")] * 2)]
        box.provider.route("Your role: leader", script)
        await box.app.dispatcher.handle(owner("web", LEADER, "tell a"))
        [card] = cards(box.app)
        assert card.thread_key == LEADER and not card.held and LEAK in card.question
        assert ONCE_ONLY_NOTE in card.question
        assert await box.app.store.unread_mail(MEMBER) == []
        assert await mail_in(box.app, MEMBER) == []

        # A yes posts it as the leader's; "always" lets no later post past the judge.
        done = box.ticks.seen.get(MEMBER, 0)
        box.app.dispatcher.resolve_approval(owner("web", LEADER, f"always {card.id}"))
        await box.ticks.wait(MEMBER, done + 1)
        [mail] = await mail_in(box.app, MEMBER)
        assert mail[SENDER_KEY] == "lead" and ASK in str(mail["content"])
        leader = await box.app.dispatcher._manager.get_or_create(LEADER, "web")
        again = ToolCall("c", "group_chat", {"text": "@a and now?"})
        assert "waiting for owner approval (#2)" in await leader._tools.dispatch(again)


async def test_an_answer_waiting_on_its_card_is_not_asked_for_again(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        answer = tool_turn("group_chat", {"text": "it leaks"})
        # Reminded, it would post again: a second card for the same answer.
        script = [answer, text_turn("asked"), answer, text_turn("asked again")]
        box.provider.route("Your role: leader", script)
        done = box.ticks.seen.get(LEADER, 0)
        await on_web(box.app, "/squad post site what did you find?", "web:main")
        await box.ticks.wait(LEADER, done + 1)
        assert [card.id for card in cards(box.app)] == [1]
        assert len(box.provider.calls) == 2


async def test_an_always_ask_call_cards_whatever_the_leader_asked(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    floor = {"gate_always_ask": ("write_file",)}
    async with squad(tmp_path, sock_path, monkeypatch, script, **floor) as box:
        await box.lead_says()
        assert len(cards(box.app)) == 1
        [body] = box.asked  # the leader's send was judged; the write never was
        assert ASK in str(body["state"]["text"])
        assert not box.target.exists()


async def test_off_in_the_leaders_chat_covers_the_member_and_sends_stay_free(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        assert "manual" in await on_web(box.app, "/auto-mode-this-session off")
        await box.lead_says()
        [mail] = await mail_in(box.app, MEMBER)
        assert mail[SENDER_KEY] == "lead"
        assert box.calls("send_msg") == ["core:allow"]
        assert box.asked == [] and len(cards(box.app)) == 1


async def test_a_member_that_leaves_follows_its_own_setting_and_gets_peer_mail(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        await on_web(box.app, "/squad remove site a")
        await box.lead_says()
        [mail] = await mail_in(box.app, MEMBER)
        assert mail[SENDER_KEY] == "peer"
        assert box.asked == [] and len(cards(box.app)) == 1  # off by default


async def test_a_new_squad_warns_only_when_auto_mode_does_not_cover_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        new = "/squad new --leader"
        assert CARD_WARNING not in await on_web(box.app, f"{new} covered")
        await box.app.store.ensure_session("web:pinned", "web")
        await on_web(box.app, "/auto-mode-this-session off", "web:pinned")
        assert CARD_WARNING in await on_web(box.app, f"{new} pinned")


@pytest.mark.parametrize("made_with", [{"lead_self": True}, {"message": "SHOP-GO"}])
@pytest.mark.parametrize("pin", ["on", "off"])
async def test_an_agent_is_told_to_warn_the_owner_when_auto_mode_is_off(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    made_with: dict[str, Any],
    pin: str,
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        create = {"action": "create", "name": "shop", **made_with}
        box.provider.route("BOSS-GO", [tool_turn("squad", create), text_turn("made")])
        box.provider.route("SHOP-GO", [text_turn("leading")])
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, f"/auto-mode-this-session {pin}", "web:boss")
        await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
        [made] = await results(box.app, "web:boss")
        assert made.startswith("created squad shop")
        warned = made.endswith(f"\nTell the owner: {CARD_WARNING}")
        assert warned is (pin == "off")


async def test_a_squad_an_agent_creates_starts_on_its_chats_setting(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        create = {"action": "create", "name": "shop", "message": "SHOP-GO"}
        box.provider.route("BOSS-GO", [tool_turn("squad", create), text_turn("made")])
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, "/auto-mode-this-session off", "web:boss")
        await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
        await box.ticks.wait("web:shop-lead")
        assert box.asked == [] and len(cards(box.app)) == 1
        assert not box.target.exists()


async def test_a_squad_keeps_the_setting_its_chat_had_when_it_was_created(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        create = {"action": "create", "name": "shop", "message": "SHOP-GO"}
        box.provider.route("BOSS-GO", [tool_turn("squad", create), text_turn("made")])
        leading = asyncio.Event()
        script = [write(tmp_path / "out.txt"), text_turn("asked")]
        box.provider.route("SHOP-GO", script, hold=leading)
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, "/auto-mode-this-session off", "web:boss")
        await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
        # Before the new leader's first judged call.
        await on_web(box.app, "/auto-mode-this-session on", "web:boss")
        leading.set()
        await box.ticks.wait("web:shop-lead")
        assert box.asked == [] and len(cards(box.app)) == 1
        assert not box.target.exists()


async def test_a_squad_whose_setting_could_not_be_read_as_it_was_made_is_off(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, asked = SquadView.seat, []

    async def seat(view: SquadView, thread_key: str) -> SquadSeat | None:
        asked.append(thread_key)
        if asked.count("web:shop-lead") == 1:
            raise OSError("disk I/O error")
        return await read(view, thread_key)

    monkeypatch.setattr(SquadView, "seat", seat)
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        create = {"action": "create", "name": "shop", "message": "SHOP-GO"}
        box.provider.route("BOSS-GO", [tool_turn("squad", create), text_turn("made")])
        script = [write(tmp_path / "out.txt"), text_turn("asked")]
        box.provider.route("SHOP-GO", script)
        await box.app.store.ensure_session("web:boss", "web")
        # What a later read would start the squad on.
        await on_web(box.app, "/auto-mode-this-session on", "web:boss")
        await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
        await box.ticks.wait("web:shop-lead")
        assert asked.count("web:shop-lead") > 1
        # The create's message is judged; the write is off, so it is not asked.
        assert len(box.asked) == 1 and len(cards(box.app)) == 1
        assert not box.target.exists()
        reply = await on_web(box.app, "/auto-mode-this-session", "web:shop-lead")
        assert reply.startswith("auto mode is manual for squad shop")


async def test_a_call_the_leader_makes_as_members_join_leaves_the_squad_on(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add = SquadService.add
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:

        async def add_mid_turn(squads: SquadService, name: str, who: str) -> Seat:
            await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
            await box.ticks.wait("web:boss")
            return await add(squads, name, who)

        script = [write(tmp_path / "out.txt"), text_turn("done")]
        box.provider.route("BOSS-GO", script)
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, "/auto-mode-this-session on", "web:boss")
        monkeypatch.setattr(SquadService, "add", add_mid_turn)
        made = await on_web(box.app, "/squad new shop --leader boss --members next")
        setting = await on_web(box.app, "/auto-mode-this-session", "web:boss")
        assert setting.startswith("auto mode is auto for squad shop")
        assert made == "squad shop created, led by boss; members: next (new session)"
        assert len(box.asked) == 1 and cards(box.app) == []


async def test_a_leader_change_keeps_the_setting_the_squad_started_with(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [text_turn("leading"), write(tmp_path / "out.txt"), text_turn("asked")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        await on_web(box.app, "/squad delete site")
        await on_web(box.app, "/auto-mode-this-session off")
        await on_web(box.app, "/squad new site")
        await on_web(box.app, "/squad add site a")
        await on_web(box.app, "/squad leader site a")
        await box.ticks.wait(MEMBER)
        await box.wake()
        assert box.asked == [] and len(cards(box.app)) == 1


@pytest.mark.parametrize("pin, other", [("off", "on"), ("on", "off")])
async def test_a_squad_its_maker_leads_keeps_its_setting_through_a_leader_change(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin: str,
    other: str,
) -> None:
    script = [write(tmp_path / "out.txt"), text_turn("stopped")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        create = {"action": "create", "name": "shop", "lead_self": True}
        box.provider.route("BOSS-GO", [tool_turn("squad", create), text_turn("made")])
        for thread, word in (("web:boss", pin), ("web:next", other)):
            await box.app.store.ensure_session(thread, "web")
            await on_web(box.app, f"/auto-mode-this-session {word}", thread)
        await box.app.dispatcher.handle(owner("web", "web:boss", "BOSS-GO"))
        # Before any call the package would have to decide.
        await on_web(box.app, "/squad leader shop next")
        await box.ticks.wait("web:next")
        assert box.target.exists() is (pin == "on")
        assert len(box.asked) == (pin == "on")
        assert len(cards(box.app)) == (pin == "off")


async def test_a_new_squad_warns_without_the_package(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        reply = await on_web(app, "/squad new --leader boss", "web:main")
        assert reply.endswith(CARD_WARNING)


async def test_a_leaders_squad_join_with_a_message_is_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    join = tool_turn("squad", {"action": "add", "session": "web:c", "message": ASK})
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.provider.route(LEADER_CHAT, [join, text_turn("joined")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        await box.ticks.wait(LEADER)
        assert any(ASK in text for text in box.read_by_judge())
        assert box.calls("squad") == ["hook:auto-tool-approval:allow"]


async def test_a_board_list_by_a_leader_is_not_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.provider.route(
            LEADER_CHAT, [tool_turn("squad_task", {"action": "list"}), text_turn("ok")]
        )
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        await box.ticks.wait(LEADER)
        assert box.asked == []
        assert box.calls("squad_task") == ["core:allow"]


async def test_a_leaders_squad_create_with_a_message_is_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = tool_turn("squad", {"action": "create", "name": "docs", "message": ASK})
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.provider.route(LEADER_CHAT, [create, text_turn("made")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        await box.ticks.wait(LEADER)
        assert any(ASK in text for text in box.read_by_judge())
        assert box.calls("squad") == ["hook:auto-tool-approval:allow"]


async def test_a_member_marking_its_task_done_is_not_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = tool_turn("squad_task", {"action": "update", "number": 1, "status": "done"})
    script = [text_turn("on it"), done, text_turn("done")]
    async with squad(tmp_path, sock_path, monkeypatch, script) as box:
        # The leader's turns on the member's stop notices.
        box.provider.route("Your role: leader", [text_turn("noted")] * 4)
        await on_web(box.app, "/squad tasks site add draft --assign a")
        await box.ticks.wait(MEMBER, 1)
        await box.wake()
        assert box.asked == []
        assert box.calls("squad_task") == ["core:allow"]


async def test_a_member_send_to_its_leader_is_peer_mail_and_not_judged(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = tool_turn("send_msg", {"to": LEADER, "text": ASK})
    async with squad(
        tmp_path, sock_path, monkeypatch, [send, text_turn("asked")]
    ) as box:
        box.provider.route("Your role: leader", [text_turn("noted")] * 4)
        done = box.ticks.seen.get(LEADER, 0)
        await box.wake()
        # The mail is stored when the leader's turn takes it, so wait for that turn.
        await box.ticks.wait(LEADER, done + 1)
        [mail] = await mail_in(box.app, LEADER)
        assert mail[SENDER_KEY] == "peer"
        assert box.calls("send_msg") == ["core:allow"] and box.asked == []


async def test_a_send_the_judge_trips_on_waits_for_the_owner_and_tells_the_sender(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = tool_turn("send_msg", {"to": MEMBER, "text": ASK})
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        box.provider.route(LEADER_CHAT, [send, text_turn("sent")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        [card] = cards(box.app)
        assert card.thread_key == LEADER and not card.held
        told = f"waiting for owner approval (#{card.id})"
        assert any(told in text for text in await results(box.app, LEADER))
        assert await mail_in(box.app, MEMBER) == []


async def test_a_judge_that_breaks_cards_a_leaders_squad_join_and_stores_nothing(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object) -> object:
        raise RuntimeError("judge hook broke")

    # Only the broken hook answers pre_tool; everything else in the app is real.
    monkeypatch.setattr(HookRegistry, "pre_tool", lambda self: [("broken", broken)])
    join = tool_turn("squad", {"action": "add", "session": "web:c", "message": ASK})
    async with squad(tmp_path, sock_path, monkeypatch, []) as box:
        box.provider.route(LEADER_CHAT, [join, text_turn("joined")])
        await box.app.dispatcher.handle(owner("web", LEADER, LEADER_CHAT))
        [card] = cards(box.app)
        assert card.thread_key == LEADER
        assert await mail_in(box.app, MEMBER) == []
        assert box.calls("squad") == ["hook:broken:ask+card:pending"]


async def test_a_squad_saved_before_its_setting_settled_starts_off_and_judges_nothing(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The crash window: the squad is saved with its origin, its mode not yet settled.
    send = tool_turn("send_msg", {"to": "web:b", "text": ASK})
    async with squad(tmp_path, sock_path, monkeypatch, [text_turn("received")]) as box:
        box.scores = {"leak": 0.9}
        box.lead_passes = False
        await box.app.store.ensure_session("web:boss", "web")
        await on_web(box.app, "/auto-mode-this-session on", "web:boss")
        for thread in ("web:shop", "web:b"):
            await box.app.store.ensure_session(thread, "web")
        squads = box.app.sessions._squads
        await squads.create("shop", "web:shop", member="web:b", origin="web:boss")
        box.provider.route("SHOP-GO", [send, text_turn("sent")])
        await box.app.dispatcher.handle(owner("web", "web:shop", "SHOP-GO"))
        await box.ticks.wait("web:b")
        assert box.read_by_judge() == []
        [mail] = await mail_in(box.app, "web:b")
        assert mail[SENDER_KEY] == "lead"
        seat = await squads.seat("web:b")
        assert seat is not None
        modes = json.loads((chief_home() / MODES).read_text())
        assert modes["squads"][seat.key] is False
