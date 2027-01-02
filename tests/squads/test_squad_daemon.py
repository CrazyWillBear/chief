"""Squads through the real daemon: the dispatcher, the socket, the web routes.

Only the model and the device transports are faked. ``/squad`` arrives the way
an owner sends it, and every route that can delete a leader is tried.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete

from chief.adapters.base import SYSTEM, Message
from chief.agent.text_owner import REMINDER
from chief.boot.app import App
from chief.owner import WEB_MAIN
from chief.persistence.models import SessionRow
from chief.persistence.squads import SquadStore
from chief.provider.base import SENDER_KEY
from chief.recipients import Recipients
from chief.socket_client import send_once
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    OWNER_HANDLE,
    STRANGER,
    Ticks,
    called,
    killed,
    mail_in,
    owner,
    rebooted,
    running,
)
from tests.peers.test_peers import settled as mail_settled
from tests.subagents.test_subagents_async import (
    AGENT_MD,
    SPAWN_PASSES,
    SUB_PROMPT,
    spawn,
)

CHOICES = ("/squad leader site a", "<new name>", "/squad delete site")
LEADER = "Your role: leader"
MEMBER = "Your role: member"
TALKING = "The owner reads your replies here"


async def state(app: App) -> dict[str, tuple[str, list[str]]]:
    """The squad rows themselves, read past the service."""
    squads = await SquadStore(app.store._factory).all()
    return {s.name: (s.leader, list(s.members)) for s in squads}


async def forget_main(app: App) -> None:
    """Take Main's row away, which nothing in chief does."""
    async with app.store._factory() as db:
        await db.execute(delete(SessionRow).where(SessionRow.thread_key == WEB_MAIN))
        await db.commit()


async def threads(app: App) -> set[str]:
    return {row["thread"] for row in await app.store.list_sessions()}


async def on_web(app: App, text: str, thread: str = "web:lead") -> str:
    """Send a command on a web thread; its answer is a ``command`` hub frame."""
    frames = app.hub.listen(thread)
    try:
        await app.dispatcher.handle(owner("web", thread, text))
        answers = []
        while not frames.empty():
            frame = frames.get_nowait()
            if frame["type"] == "command":
                answers.append(str(frame["text"]))
        return "\n".join(answers)
    finally:
        app.hub.drop(frames)


def calls_with(provider: FakeProvider, marker: str) -> list[list[dict[str, Any]]]:
    """The model calls whose messages contain ``marker``."""
    return [c for c in provider.calls if marker in json.dumps(c)]


async def settled(app: App, thread: str, reply: str) -> None:
    """Wait until a thread's transcript ends with the assistant's ``reply``."""

    async def until() -> None:
        while True:
            messages = await app.store.load(thread)
            if messages and messages[-1].get("content") == reply:
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(until(), timeout=5)


async def heard(app: App, thread: str, text: str) -> None:
    """Wait until some message in a thread's transcript holds ``text``."""

    async def until() -> None:
        while not any(
            text in str(m.get("content")) for m in await app.store.load(thread)
        ):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(until(), timeout=5)


async def wakes_done(app: App) -> None:
    """Wait out the woken turns: shutdown cancelling one mid-query locks SQLite."""
    await mail_settled(app)


def from_chief(thread: str, text: str) -> Message:
    """A turn's input to a member, which takes no owner text."""
    return Message("web", SYSTEM, thread, text)


async def next_prompt(provider: FakeProvider, app: App, thread: str) -> str:
    """Run a turn on a web thread; the system prompt it ran under."""
    await app.dispatcher.handle(from_chief(thread, "hi"))
    return str(provider.calls[-1][0]["content"])


def leader_turns() -> list[list[Any]]:
    """Enough leader answers for its notices and a talk of its own."""
    return [text_turn("leader ok") for _ in range(5)]


def member_turns(marker: str) -> list[list[Any]]:
    """A member's turn: one read, then its answer once it runs again."""
    return [
        tool_turn("read_file", {"path": "README.md"}),
        text_turn(f"{marker} done"),
    ]


@asynccontextmanager
async def squad_of_two(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[App]:
    """A daemon with squad ``site``: web:lead leading web:a."""
    async with running(tmp_path, sock_path, provider, **overrides) as (app, _, _web):
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        yield app
        await wakes_done(app)


@pytest.mark.parametrize("surface", ["web", "imessage", "terminal"])
async def test_every_verb_works_on_every_channel(
    tmp_path: Path, sock_path: Path, surface: str
) -> None:
    provider = FakeProvider([text_turn("on it")])
    async with running(tmp_path, sock_path, provider) as (app, device, _):
        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")

        async def say(text: str) -> str:
            if surface == "web":
                return await on_web(app, text, "web:elsewhere")
            if surface == "terminal":
                return await send_once(str(sock_path), "t", text, read_timeout=5)
            sent = len(device.sent)
            await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, text))
            return "\n".join(reply for _, reply in device.sent[sent:])

        ticks = Ticks(app)
        assert "created" in await say("/squad new site --leader lead")
        assert "joined" in await say("/squad add site a")
        assert "new session" in await say(
            "/squad add site api --model v/opus --effort high"
        )
        assert "led by lead; members: a, api" in await say("/squad list")
        assert "shop" in await say("/squad rename site shop")
        assert "a now leads" in await say("/squad leader shop a")
        await ticks.wait("web:a")
        assert await state(app) == {"shop": ("web:a", ["web:api", "web:lead"])}
        assert "left" in await say("/squad remove shop lead")
        assert "--effort" in await say("/squad add shop b --speed 9")
        assert "deleted" in await say("/squad delete shop --sessions")
        assert await state(app) == {}
        assert "web:api" not in await threads(app)
        assert {"web:lead", "web:a"} <= await threads(app)


async def test_stranger_and_terminal_threads_are_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        for thread in (STRANGER, "cli:a", "main"):
            assert "error" in await on_web(app, f"/squad add site {thread}")
        for thread in (STRANGER, "cli:a"):
            assert "error" in await on_web(app, f"/squad leader site {thread}")
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_a_schedules_text_cannot_change_squads(
    tmp_path: Path, sock_path: Path
) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        await app.dispatcher.handle(
            Message("web", "system", "web:lead", "/squad delete site")
        )
        assert await state(app) == {"site": ("web:lead", ["web:a"])}


async def test_no_route_deletes_a_leader_with_members(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [
            tool_turn("session", {"action": "delete", "thread_key": "web:lead"}),
            text_turn("it refused"),
        ]
    )
    async with squad_of_two(
        tmp_path, sock_path, provider, gate_approved=("session",)
    ) as app:
        await app.store.ensure_session("web:spare", "web")
        await app.dispatcher.handle(owner("web", "web:main", "delete web:lead"))
        [result] = [
            str(m["content"])
            for m in await app.store.load("web:main")
            if m["role"] == "tool"
        ]
        removed = await on_web(app, "/squad remove site lead", "web:main")
        assert "error" in removed and all(choice in removed for choice in CHOICES)
        # An outside session may not delete a squad's session at all.
        assert "error" in result and "leader, web:lead" in result
        pruned = await on_web(app, "/prune", "web:main")
        assert pruned == "pruned 1 web buffer(s), kept 2 in squads"
        assert "web:spare" not in await threads(app)
        assert await state(app) == {"site": ("web:lead", ["web:a"])}
        assert {"web:lead", "web:a"} <= await threads(app)


async def test_the_web_route_refuses_a_leader_with_members(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, FakeProvider([])) as (app, client, _):

        async def delete(thread: str) -> httpx.Response:
            return await client.post("/delete", json={"thread": thread})

        for thread in ("web:lead", "web:a"):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, "/squad add site a")
        response = await delete("web:lead")
        assert response.status_code == 409
        assert all(choice in response.text for choice in CHOICES)
        assert "web:lead" in await threads(app)
        # The last member's session goes, and the squad with it.
        assert (await delete("web:a")).status_code == 200
        assert await state(app) == {}
        assert (await delete("web:lead")).status_code == 200


async def test_a_new_leader_runs_on_its_model_and_hears_about_the_squad(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("got it")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        reply = await on_web(app, "/squad leader site boss --model v/big --effort high")
        assert reply.startswith("boss (new session) now leads squad site")
        await ticks.wait("web:boss")
        assert provider.models == ["v/big"]
        assert provider.samplings[0].effort == "high"
        first = await mail_in(app, "web:boss")
        assert len(first) == 1
        assert "from chief]" in first[0]["content"]
        assert "You now lead squad site" in first[0]["content"]
        assert "web:a, web:lead" in first[0]["content"]
        assert "tasks" not in first[0]["content"]
        assert await state(app) == {"site": ("web:boss", ["web:a", "web:lead"])}


async def test_a_new_leader_is_told_the_squads_open_tasks(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn("ok")] * 10)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        busy = ["web:lead", "web:a"]
        app.dispatcher.hold(busy)  # so their task mail starts no turn yet
        for command in (
            'tasks site add "draft" --assign a',
            'tasks site add "dropped"',
            'tasks site add "ship"',
            "tasks site edit 2 --status cancelled",
            "leader site boss",
        ):
            await on_web(app, f"/squad {command}", "web:main")
        await ticks.wait("web:boss")
        [first] = await mail_in(app, "web:boss")
        listed = (
            "Open tasks on this squad's board:\n#1 [todo] draft (a)\n#3 [todo] ship"
        )
        assert listed in first["content"]
        for thread in busy:
            app.dispatcher.release(thread)


async def assert_owners_mail(app: App, thread: str, text: str) -> None:
    """Check a thread's first message is the owner's own, saved as mail."""
    [first] = await mail_in(app, thread)
    assert first[SENDER_KEY] == "owner"
    [saved] = await app.store.read_mail(thread, "owner", 5)
    assert saved.sender == "owner"
    # No untrusted frame: exactly the header, the owner's words and the close.
    assert first["content"].endswith(
        f"[message {saved.id} from the owner]\n{text}\n[end message {saved.id}]"
    )


@pytest.mark.parametrize(
    "command",
    [
        "/session new job --squad site --message count",
        "/squad add site job --message count",
    ],
)
async def test_a_members_first_message_from_the_owner_is_stored_as_the_owners(
    tmp_path: Path, sock_path: Path, command: str
) -> None:
    provider = FakeProvider([text_turn("counted")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await on_web(app, command)
        await ticks.wait("web:job")
        await assert_owners_mail(app, "web:job", "count")


async def test_the_prompt_follows_roles_and_members_without_a_wake(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn(str(n)) for n in range(6)])
    prompt = partial(next_prompt, provider)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        leader = await prompt(app, "web:lead")
        assert "Your role: leader" in leader and "Members: web:a\n" in leader
        await on_web(app, "/squad add site b")
        await on_web(app, "/squad remove site a")
        assert len(provider.calls) == 1  # joins and leaves wake nobody
        assert await app.store.unread_threads() == []
        assert "Members: web:b\n" in await prompt(app, "web:lead")
        assert "<squad>" not in await prompt(app, "web:a")

        ticks = Ticks(app)
        await on_web(app, "/squad leader site b")
        await ticks.wait("web:b")
        demoted = await prompt(app, "web:lead")
        assert "Your role: member" in demoted and "Leader: web:b\n" in demoted
        assert "Your role: leader" in await prompt(app, "web:b")


async def test_joining_and_leaving_a_squad_changes_the_next_prompt(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn(str(n)) for n in range(4)])
    prompt = partial(next_prompt, provider)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        member = await prompt(app, "web:a")
        assert "The owner may write to you" in member and TALKING not in member
        leader = await prompt(app, "web:lead")
        assert TALKING in leader and "speak to the owner for the squad" in leader
        await on_web(app, "/squad add site b")  # so the squad outlives web:a's leave
        await on_web(app, "/squad remove site a")
        left = await prompt(app, "web:a")
        assert TALKING in left and "The owner may write to you" not in left
        await on_web(app, "/squad add site a")
        assert TALKING not in await prompt(app, "web:a")


async def test_the_task_board_is_offered_only_in_a_squad_and_posting_to_all(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([text_turn(str(n)) for n in range(4)])

    async def offered(app: App, thread: str) -> set[str]:
        await next_prompt(provider, app, thread)
        names = {spec.name for spec in provider.tool_specs[-1]}
        return names & {"squad", "group_chat", "squad_task"}

    async with squad_of_two(tmp_path, sock_path, provider) as app:
        for thread in ("web:lead", "web:a"):
            tools = await offered(app, thread)
            assert tools == {"squad", "group_chat", "squad_task"}
        assert await offered(app, "web:main") == {"squad", "group_chat"}
        await on_web(app, "/squad delete site")
        assert await offered(app, "web:lead") == {"squad", "group_chat"}


async def test_a_chat_that_creates_a_squad_gets_its_tasks_in_the_same_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    create = {"action": "create", "name": "site", "lead_self": True}
    provider = FakeProvider(
        [tool_turn("squad_task", {"action": "list"}), tool_turn("squad", create)]
        + [tool_turn("squad_task", {"action": "list"}, "t2"), text_turn("done")]
    )
    async with running(
        tmp_path, sock_path, provider, gate_approved=("squad", "squad_task")
    ) as (app, _, _web):
        await app.dispatcher.handle(owner("web", "web:main", "go"))
        results = [m["content"] for m in provider.calls[3] if m["role"] == "tool"]
        assert "not available here" in results[0]
        assert "not available" not in results[2] and "error" not in results[2]


async def test_squads_survive_a_restart(tmp_path: Path, sock_path: Path) -> None:
    async with squad_of_two(tmp_path, sock_path, FakeProvider([])) as app:
        await on_web(app, "/squad add site made")
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _web):
        assert await state(app) == {"site": ("web:lead", ["web:a", "web:made"])}
        refused = await on_web(app, "/squad remove site lead")
        assert "still has members" in refused
        deleted = await on_web(app, "/squad delete site --sessions")
        assert deleted.endswith("made for it: made")
        assert {"web:lead", "web:a"} <= await threads(app)
        assert "web:made" not in await threads(app)


async def test_deleting_the_squad_from_its_own_created_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    async with running(tmp_path, sock_path, FakeProvider([])) as (app, _, _web):
        await on_web(app, "/squad new site --leader boss", "web:main")
        reply = await asyncio.wait_for(
            on_web(app, "/squad delete site --sessions", "web:boss"), 5
        )
        assert reply.endswith("made for it: boss")
        assert "web:boss" not in await threads(app)


async def test_stop_ends_each_members_turn_at_its_next_tool_step(
    tmp_path: Path, sock_path: Path
) -> None:
    hold_a, hold_b = asyncio.Event(), asyncio.Event()
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route("WORK-A", member_turns("WORK-A"), hold=hold_a)
    provider.route("WORK-B", member_turns("WORK-B"), hold=hold_b)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad add site b")
        turns = [
            asyncio.create_task(app.dispatcher.handle(from_chief("web:a", "WORK-A"))),
            asyncio.create_task(app.dispatcher.handle(from_chief("web:b", "WORK-B"))),
        ]
        await called(provider, "WORK-A")
        await called(provider, "WORK-B")
        assert await on_web(app, "/squad stop site") == (
            "squad site stopped; its members are held until /squad resume"
        )
        hold_a.set()
        hold_b.set()
        await asyncio.gather(*turns)

        for thread, marker in (("web:a", "WORK-A"), ("web:b", "WORK-B")):
            assert len(calls_with(provider, marker)) == 1
            assert (await app.store.load(thread))[-1]["role"] == "tool"

        await app.dispatcher.handle(owner("web", "web:lead", "LEAD-TALK"))
        last = (await app.store.load("web:lead"))[-1]
        assert (last["role"], last["content"]) == ("assistant", "leader ok")
        await heard(app, "web:lead", "was stopped")

        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "WORK-A done")
        await settled(app, "web:b", "WORK-B done")
        for marker in ("WORK-A", "WORK-B"):
            [_, after] = calls_with(provider, marker)
            assert after[-1]["role"] == "tool"
            assert len(calls_with(provider, marker)) == 2
        await heard(app, "web:lead", "was resumed")


async def test_messages_and_schedules_wait_for_the_resume(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route(MEMBER, [text_turn("answered both")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        await on_web(app, "/squad stop site")
        await app.peers.router.send("web:lead", Recipients(("web:a",)), "PEER-NOTE")
        await app.dispatcher.handle(Message("web", SYSTEM, "web:a", "SCHEDULE-TICK"))
        assert calls_with(provider, MEMBER) == []
        assert any(
            "SCHEDULE-TICK" in str(m["content"]) for m in await app.store.load("web:a")
        )

        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "answered both")
        [call] = calls_with(provider, MEMBER)
        for note in ("PEER-NOTE", "SCHEDULE-TICK"):
            assert note in json.dumps(call)


@pytest.mark.parametrize("release", ["/squad remove site a", "/squad delete site"])
async def test_leaving_a_stopped_squad_answers_what_was_held(
    tmp_path: Path, sock_path: Path, release: str
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route("HELD-NOTE", [text_turn("answered it")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        await on_web(app, "/squad stop site")
        await app.dispatcher.handle(from_chief("web:a", "HELD-NOTE"))
        await app.peers.router.send("web:lead", Recipients(("web:a",)), "HELD-MAIL")
        await heard(app, "web:a", "HELD-MAIL")
        assert calls_with(provider, "HELD-NOTE") == []

        await on_web(app, release)
        await settled(app, "web:a", "answered it")
        [call] = calls_with(provider, "HELD-NOTE")
        assert "HELD-MAIL" in json.dumps(call)


async def test_a_held_member_promoted_to_leader_answers_what_was_held(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad stop site")
        await app.dispatcher.handle(from_chief("web:a", "HELD-NOTE"))
        assert calls_with(provider, "HELD-NOTE") == []

        await on_web(app, "/squad leader site a")
        await settled(app, "web:a", "leader ok")
        assert len(calls_with(provider, "HELD-NOTE")) == 1


async def test_a_fresh_schedule_leaves_a_stopped_members_transcript(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route(MEMBER, [text_turn("answered both")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, "/squad stop site")
        await app.dispatcher.handle(from_chief("web:a", "KEEP-ME"))
        schedule_id = await app.cron_service.create(
            description="tick",
            spec="@every 0.05",
            wake_channel="web",
            wake_thread="web:a",
            prompt="FRESH-TICK",
            fresh=True,
        )
        # Restarted to read the new schedule now, not at its next poll.
        await app.cron_service.stop()
        app.cron_service.start()
        try:
            await heard(app, "web:a", "FRESH-TICK")
        finally:
            await app.cron_service.delete(schedule_id)
        await heard(app, "web:a", "KEEP-ME")
        assert calls_with(provider, MEMBER) == []

        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "answered both")
        [call] = calls_with(provider, MEMBER)
        for note in ("KEEP-ME", "FRESH-TICK"):
            assert note in json.dumps(call)


async def test_a_subagent_of_a_stopped_member_makes_no_further_call(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route(
        SUB_PROMPT,
        [tool_turn("read_file", {"path": "README.md"}), text_turn("never")],
        hold=hold,
    )
    provider.route("SPAWN-WORK", [spawn(wait=True), text_turn("never")])
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "researcher.md").write_text(AGENT_MD)
    async with squad_of_two(
        tmp_path, sock_path, provider, agents_dir=agents, **SPAWN_PASSES
    ) as app:
        turn = asyncio.create_task(
            app.dispatcher.handle(from_chief("web:a", "SPAWN-WORK"))
        )
        await called(provider, SUB_PROMPT)
        await on_web(app, "/squad stop site")
        hold.set()
        await asyncio.wait_for(turn, 5)

        assert len(calls_with(provider, SUB_PROMPT)) == 1
        assert len(calls_with(provider, "SPAWN-WORK")) == 1
        [result] = [m for m in await app.store.load("web:a") if m["role"] == "tool"]
        assert "stopped with its squad" in str(result["content"])


async def test_a_stopped_member_makes_no_call_after_a_restart_until_resume(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route("WORK-A", member_turns("WORK-A"), hold=hold)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        turn = asyncio.create_task(app.dispatcher.handle(from_chief("web:a", "WORK-A")))
        await called(provider, "WORK-A")
        assert app.peers is not None
        await on_web(app, "/squad stop site")
        await app.peers.router.send("web:lead", Recipients(("web:a",)), "MAIL-HELD")
        left = killed(tmp_path, "dead")
        turn.cancel()

    second = FakeProvider([])
    second.route(LEADER, leader_turns())
    second.route("WORK-A", member_turns("WORK-A"))
    async with rebooted(left, sock_path, second) as app:
        assert calls_with(second, MEMBER) == []
        assert await on_web(app, "/squad list") == (
            "squad site (stopped): led by lead; members: a; spent $0.00, no limit; "
            "some calls report no cost"
        )
        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "WORK-A done")
        # The resumed turn runs its read, then its answer: two calls, not one.
        assert len(calls_with(second, "WORK-A")) == 2
        await wakes_done(app)


async def test_input_arriving_while_a_stopped_member_finishes_its_tool_is_kept(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route("WORK-A", member_turns("WORK-A"), hold=hold)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        turn = asyncio.create_task(app.dispatcher.handle(from_chief("web:a", "WORK-A")))
        await called(provider, "WORK-A")
        await on_web(app, "/squad stop site")
        await app.peers.router.send("web:lead", Recipients(("web:a",)), "PEER-MID")
        hold.set()
        await asyncio.wait_for(turn, 5)

        assert len(calls_with(provider, "WORK-A")) == 1
        await heard(app, "web:a", "PEER-MID")
        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "WORK-A done")
        [_, after] = calls_with(provider, "WORK-A")
        assert "PEER-MID" in json.dumps(after)


async def test_an_idle_stopped_members_held_mail_is_answered_after_a_restart(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    provider.route(MEMBER, [text_turn("MAIL answered")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        await on_web(app, "/squad stop site")
        await app.peers.router.send("web:lead", Recipients(("web:a",)), "MAIL-IDLE")
        left = killed(tmp_path, "dead")

    second = FakeProvider([])
    second.route(LEADER, leader_turns())
    second.route(MEMBER, [text_turn("MAIL answered")])
    async with rebooted(left, sock_path, second) as app:
        assert calls_with(second, MEMBER) == []
        await on_web(app, "/squad resume site")
        await settled(app, "web:a", "MAIL answered")
        [call] = calls_with(second, MEMBER)
        assert "MAIL-IDLE" in json.dumps(call)
        await wakes_done(app)


async def test_an_imessage_leader_stops_and_resumes_its_squad_without_a_name(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, leader_turns())
    async with running(tmp_path, sock_path, provider) as (app, device, _web):

        async def say(text: str) -> str:
            sent = len(device.sent)
            await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, text))
            return "\n".join(reply for _, reply in device.sent[sent:])

        assert "created" in await say("/squad new site")
        assert "joined" in await say("/squad add site a")
        assert "squad site stopped" in await say("/squad stop")
        assert "site (stopped)" in await say("/squad list")
        await heard(app, OWNER_HANDLE, "was stopped")
        assert "squad site resumed" in await say("/squad resume")
        await heard(app, OWNER_HANDLE, "was resumed")
        assert calls_with(provider, MEMBER) == []
        await wakes_done(app)


async def test_an_imessage_leader_woken_by_mail_reaches_the_phone_by_text_owner(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    texted = tool_turn("text_owner", {"text": "site is stopped"})
    provider.route(LEADER, [text_turn("unsent"), texted, *leader_turns()])
    async with running(tmp_path, sock_path, provider) as (app, device, _web):
        for command in ("/squad new site", "/squad add site a", "/squad stop"):
            await app.dispatcher.handle(owner("imessage", OWNER_HANDLE, command))
        await heard(app, OWNER_HANDLE, "was stopped")
        await wakes_done(app)
        said = [reply for _, reply in device.sent]
        assert "site is stopped" in said and "unsent" not in said
    reminded = [c for c in provider.calls if c[-1]["content"] == REMINDER["content"]]
    assert reminded


def post_to(text: str) -> list[Any]:
    return tool_turn("group_chat", {"text": text})


def pings(to: str, turns: int) -> list[list[Any]]:
    """Each turn posts one ``@to`` message to the board and then stops."""
    return [
        entry
        for i in range(turns)
        for entry in (post_to(f"@{to} ping {i}"), text_turn("posted"))
    ]


async def test_a_group_chat_pair_pauses_and_a_post_kept_meanwhile_is_read_on_resume(
    tmp_path: Path, sock_path: Path
) -> None:
    # The leader and member post "@" to each other until the pair pauses; the
    # leader's post during the pause is kept and read once the owner resumes.
    lead, member = "web:lead", "web:a"
    provider = FakeProvider([post_to("@a ping 0"), text_turn("posted")])
    provider.route(
        "post now",
        [post_to("@a the fix"), text_turn("posted")] + [text_turn("ok")] * 20,
    )
    # A session's messages name the other's posts, so each side routes on those.
    provider.route("New, from a,", pings("a", 15))
    provider.route("New, from lead,", pings("lead", 15))
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        router = app.peers.router

        def loop_calls() -> list[Any]:
            return [c for c in provider.calls if "ping" in json.dumps(c)]

        await app.dispatcher.handle(owner("web", lead, "go"))
        await wakes_done(app)  # ends once nothing wakes either of the pair
        assert len(router.paused_pairs()) == 1
        assert len(loop_calls()) < 60  # what the 15 scripted turns a side would make

        await app.dispatcher.handle(owner("web", lead, "post now"))
        results = [m["content"] for m in provider.calls[-1] if m["role"] == "tool"]
        assert "not woken" in results[-1]
        assert len(router.paused_pairs()) == 1

        await app.dispatcher.handle(
            owner("web", lead, f"/session resume {lead} {member}")
        )
        assert router.paused_pairs() == []
        await heard(app, member, "the fix")
        await wakes_done(app)


async def test_the_leader_reads_the_owners_words_to_its_member_at_its_next_turn(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route(LEADER, [text_turn("noted")])
    provider.route(MEMBER, [text_turn("on it")])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await app.dispatcher.handle(owner("web", "web:a", "SHIP-IT-7"))
        await wakes_done(app)
        # The note wakes nothing: the leader has had no turn yet.
        assert not [c for c in provider.calls if LEADER in json.dumps(c)]

        await app.dispatcher.handle(owner("web", "web:lead", "how is it going"))
        await wakes_done(app)
        leader_turns = [c for c in provider.calls if LEADER in json.dumps(c)]
        assert any("SHIP-IT-7" in json.dumps(c) for c in leader_turns)
