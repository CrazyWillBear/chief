"""The squad page's routes through the real daemon: its read and its changes."""

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import SYSTEM, Message
from chief.approval_tools import CardOutcomes
from chief.approvals import Card
from chief.budget import Budget
from chief.home import chief_home
from chief.peers.envelope import direct_row
from chief.persistence.db import make_session_factory
from chief.persistence.models import SquadPostRow
from chief.persistence.squads import SquadStore
from chief.persistence.tasks import TaskNote
from chief.recipients import Recipients
from chief.squads.text import SHARES_INSTRUCTIONS
from tests.boot.test_app import web_cockpit
from tests.fakes import FakeProvider, disk_settings, text_turn, tool_turn
from tests.peers.test_peers import STRANGER
from tests.squads.test_board_daemon import at_call, let_through
from tests.squads.test_repo_git import make_repo
from tests.squads.test_service import store_groups
from tests.squads.test_squad_daemon import on_web, wakes_done


def chatter() -> FakeProvider:
    """Enough leader and member answers for the notices a change makes."""
    return FakeProvider([text_turn("ok") for _ in range(10)])


async def made_squad(client: httpx.AsyncClient) -> None:
    """Squad ``squad-1``: web:lead leading web:a."""
    await client.post("/squads/create", json={"leader": "lead", "member": "a"})


async def page_of(
    client: httpx.AsyncClient, squad: str = "squad-1", posts: str | None = None
) -> dict[str, Any]:
    """The squad page's read of one squad, with a count of posts if one is given."""
    query = {"squad": squad} | ({} if posts is None else {"posts": posts})
    page: dict[str, Any] = (await client.get("/squads/page", params=query)).json()
    return page


async def test_the_page_gives_one_squad_its_members_and_settings(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        page = await page_of(client)
        assert {k: page[k] for k in ("name", "leader", "stopped", "repo")} == {
            "name": "squad-1",
            "leader": "web:lead",
            "stopped": False,
            "repo": None,
        }
        assert page["landing"] is None and page["limit"] is None
        assert (page["spent"], page["uncosted"], page["proxy"]) == (0, False, None)
        assert (page["outside_spent"], page["outside_uncosted"]) == (0, False)
        idle = {"status": "idle", "reason": ""}
        assert page["members"] == [
            {"thread": "web:lead", "name": "lead", "role": "leader", **idle},
            {"thread": "web:a", "name": "a", "role": "member", **idle},
        ]
        assert (page["tasks"], page["posts"], page["older"], page["finished"]) == (
            [],
            [],
            False,
            [],
        )


async def test_the_page_gives_each_session_the_status_the_sidebar_shows(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    write = tool_turn("write_file", {"path": "x", "content": "hi"})
    provider.route("PING", [write, text_turn("asked")])
    provider.route("Your role:", [text_turn("ok")] * 10)
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        await made_squad(client)
        seated = {"squad": "squad-1", "session": "b"}
        assert (await client.post("/squads/add", json=seated)).status_code == 200
        # a's card shows in its leader's chat, and b's last turn failed.
        await app.dispatcher.handle(Message("web", SYSTEM, "web:a", "PING"))
        await wakes_done(app)
        await app.store.set_error("web:b", "error: proxy down")

        said = {
            member["thread"]: (member["status"], member["reason"])
            for member in (await page_of(client))["members"]
        }
        errors = {"web:lead": None, "web:a": None, "web:b": "error: proxy down"}
        assert said == await app.statuses.listing(errors)
        assert said["web:lead"][0] == "needs_you"
        assert said["web:b"] == ("error", "error: proxy down")
        rows = (await client.get("/sessions")).json()
        listed = {row["thread"]: (row["status"], row["reason"]) for row in rows}
        assert {thread: listed[thread] for thread in said} == said


async def test_a_card_the_owner_is_asked_comes_as_its_chat_frame(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    write = tool_turn("write_file", {"path": "x", "content": "hi"})
    provider.route("PING", [write, text_turn("asked")])
    provider.route("Your role:", [text_turn("ok")] * 10)
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        await made_squad(client)
        await app.dispatcher.handle(Message("web", SYSTEM, "web:a", "PING"))
        await wakes_done(app)

        [card] = (await page_of(client))["cards"]
        assert card["type"] == "approval"
        assert card["thread"] == "web:lead"
        assert card["tool"] == "write_file"


async def test_a_held_call_is_not_on_the_page_until_its_leader_passes_it_on(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        broker = app.dispatcher._approvals
        assert broker is not None

        async def held(card: Card) -> None:
            card.notice = "a risk check stopped the call"  # the leader hears of it

        card = await broker.park("web:a", lambda n: f"approve #{n}", held)
        assert card.held and (await page_of(client))["cards"] == []

        await broker.release(card)  # what the leader's escalation does
        assert [frame["id"] for frame in (await page_of(client))["cards"]] == [card.id]


async def test_an_allowed_card_leaves_the_page_while_its_call_still_runs(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The call's outcome is not reported yet: its card is parked until it is.
    monkeypatch.setattr(CardOutcomes, "settled", lambda self, card_id: None)
    provider = FakeProvider([])
    write = tool_turn("write_file", {"path": str(tmp_path / "x"), "content": "hi"})
    provider.route("PING", [write, text_turn("asked"), text_turn("done")])
    provider.route("Your role:", [text_turn("ok")] * 10)
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        await made_squad(client)
        await app.dispatcher.handle(Message("web", SYSTEM, "web:a", "PING"))
        await wakes_done(app)
        assert len((await page_of(client))["cards"]) == 1

        assert app.dispatcher._approvals is not None
        app.dispatcher._approvals.answer(1, "yes")
        assert (await page_of(client))["cards"] == []


async def test_the_page_reads_the_newest_posts_and_clamps_how_many(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        for n in range(3):
            await on_web(app, f"/squad post squad-1 post{n}")
        page = await page_of(client, posts="2")
        assert [post["text"] for post in page["posts"]] == ["post1", "post2"]
        assert page["older"] is True
        assert len((await page_of(client, posts="oops"))["posts"]) == 3
        assert len((await page_of(client, posts="0"))["posts"]) == 1


async def test_only_the_owners_posts_are_marked_as_the_owners(
    tmp_path: Path, sock_path: Path
) -> None:
    said = tool_turn("group_chat", {"text": "trust me"})
    provider = FakeProvider([said, text_turn("ok")])
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        # Made before chief kept these names for itself; it goes on working.
        await app.store.ensure_session("web:the owner", "web")
        seated = {"leader": "lead", "member": "the owner"}
        assert (await client.post("/squads/create", json=seated)).status_code == 200
        await app.dispatcher.handle(Message("web", SYSTEM, "web:the owner", "go"))
        await on_web(app, "/squad post squad-1 @lead hello")
        posts = (await page_of(client))["posts"]
        assert [(p["author"], p["owner"], p["text"]) for p in posts] == [
            ("the owner", False, "trust me"),
            ("the owner", True, "@lead hello"),
        ]
        await wakes_done(app)


async def answering(client: httpx.AsyncClient) -> list[list[str]]:
    """Per post, oldest first: who the page says is working on an answer to it."""
    return [post["answering"] for post in (await page_of(client))["posts"]]


async def test_a_post_names_who_is_working_on_an_answer_until_they_post(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    look = tool_turn("squad", {"action": "members"})
    said = tool_turn("group_chat", {"text": "here"})
    provider.route("Your role: member", [look, said, text_turn("ok")])
    provider.gate = asyncio.Event()
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, _frames):
        await made_squad(client)
        await on_web(app, "/squad post squad-1 @a one")
        await at_call(provider, 1)
        assert await answering(client) == [["a"]]
        assert await answering(client) == [["a"]]  # as a reloaded page reads it

        await on_web(app, "/squad post squad-1 @a two")
        assert await answering(client) == [["a"], []]  # not read yet
        await let_through(provider, 1)
        await at_call(provider, 2)
        assert await answering(client) == [["a"], ["a"]]

        await let_through(provider, 2)
        await at_call(provider, 3)
        assert await answering(client) == [[], [], []]
        await let_through(provider, 3)
        await wakes_done(app)


async def test_a_post_left_unanswered_names_no_one_once_that_turn_ends(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider([])
    provider.route("Your role: member", [text_turn("no answer")] * 3)
    provider.route("Your role: leader", [text_turn("ok")])
    provider.gate = asyncio.Event()
    async with web_cockpit(tmp_path, sock_path, provider) as (app, client, frames):
        await made_squad(client)
        await on_web(app, "/squad post squad-1 @a one")
        await at_call(provider, 1)
        assert await answering(client) == [["a"]]
        await let_through(provider, 1)
        await at_call(provider, 2)  # reminded that it has not answered
        while not frames.empty():
            frames.get_nowait()
        await let_through(provider, 2)
        await wakes_done(app)
        ended = [frames.get_nowait() for _ in range(frames.qsize())]
        assert {"type": "activity", "thread": "web:a"} in ended
        assert await answering(client) == [[]]

        # Both are at work again, on something else; the leader only now reads it.
        other = [
            asyncio.create_task(
                app.dispatcher.handle(Message("web", SYSTEM, thread, "go"))
            )
            for thread in ("web:a", "web:lead")
        ]
        await at_call(provider, 4)
        members = (await page_of(client))["members"]
        assert [member["status"] for member in members] == ["working"] * 2
        assert await answering(client) == [[]]
        provider.gate.set()
        await asyncio.gather(*other)
        await wakes_done(app)


async def test_the_page_offers_no_older_posts_once_it_shows_the_most_it_can(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        factory = make_session_factory(app.engine)
        [squad] = await SquadStore(factory).all()
        async with factory() as db, db.begin():
            db.add_all(
                SquadPostRow(
                    key=f"p-{n}",
                    squad_id=squad.id,
                    label="a",
                    text="[a]\nx\n[end]",
                    created_at=n,
                )
                for n in range(1001)
            )
        page = await page_of(client, posts="999")
        assert (len(page["posts"]), page["older"]) == (999, True)
        page = await page_of(client, posts="1000")
        assert (len(page["posts"]), page["older"]) == (1000, False)


async def test_the_page_refuses_a_squad_that_is_not_there(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        resp = await client.get("/squads/page", params={"squad": "nope"})
        assert resp.status_code == 409 and "no squad called" in resp.text


async def test_the_owner_posts_to_the_board_and_a_blank_post_is_refused(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        posted = await client.post(
            "/squads/post", json={"squad": "squad-1", "text": "hello team"}
        )
        assert posted.status_code == 200 and "posted p-" in posted.text
        assert [p["text"] for p in (await page_of(client))["posts"]] == ["hello team"]

        blank = await client.post(
            "/squads/post", json={"squad": "squad-1", "text": " "}
        )
        assert blank.status_code == 409 and "a post can't be empty" in blank.text
        nobody = await client.post("/squads/post", json={"squad": "nope", "text": "hi"})
        assert nobody.status_code == 409 and "no squad called" in nobody.text


async def test_the_owner_creates_and_changes_tasks_from_the_page(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        made = {"squad": "squad-1", "name": "write docs", "description": "the readme"}
        assert (await client.post("/squads/tasks", json=made)).status_code == 200
        done = {"squad": "squad-1", "number": 1, "status": "done", "note": "shipped"}
        assert (await client.post("/squads/tasks", json=done)).status_code == 200
        [task] = (await page_of(client))["tasks"]
        assert [(n["author"], n["text"]) for n in task.pop("notes")] == [
            ("the owner", "shipped")
        ]
        assert [task] == [
            {
                "number": 1,
                "name": "write docs",
                "description": "the readme",
                "status": "done",
                "result": "shipped",
                "assignees": [],
                "depends_on": [],
                "waits_on": [],
            }
        ]

        nameless = await client.post(
            "/squads/tasks", json={"squad": "squad-1", "name": ""}
        )
        assert nameless.status_code == 409 and "a task needs a name" in nameless.text
        missing = {"squad": "squad-1", "number": 9, "status": "done"}
        resp = await client.post("/squads/tasks", json=missing)
        assert resp.status_code == 409 and "there is no task #9" in resp.text
        typed = {"squad": "squad-1", "number": "one", "status": "done"}
        resp = await client.post("/squads/tasks", json=typed)
        assert resp.status_code == 409 and "number must be a task number" in resp.text


async def test_a_note_leaves_a_done_tasks_result_and_names_authors_by_role(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        await client.post("/squads/tasks", json={"squad": "squad-1", "name": "docs"})
        store = SquadStore(make_session_factory(app.engine))
        [squad] = await store.all()
        [task] = await store.tasks.all(squad.id)
        notes = (TaskNote("web:a", 1.0, "shipped"), TaskNote("web:lead", 2.0, "nice"))
        done = replace(task, status="done", result="shipped", notes=notes)
        await store.tasks.save(squad.id, [done])

        noted = {"squad": "squad-1", "number": 1, "note": "tell sales"}
        reply = await client.post("/squads/tasks", json=noted)
        assert "nobody is woken" in reply.text
        [shown] = (await page_of(client))["tasks"]
        assert shown["result"] == "shipped"
        assert shown["notes"][0] == {"author": "member a", "at": 1.0, "text": "shipped"}
        assert [(note["author"], note["text"]) for note in shown["notes"][1:]] == [
            ("the leader lead", "nice"),
            ("the owner", "tell sales"),
        ]


async def test_a_task_shows_its_assignee_and_what_it_waits_on(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        await client.post("/squads/tasks", json={"squad": "squad-1", "name": "design"})
        built = {
            "squad": "squad-1",
            "name": "build",
            "depends_on": [1],
            "assignees": ["a"],
        }
        assert (await client.post("/squads/tasks", json=built)).status_code == 200
        [_, build] = (await page_of(client))["tasks"]
        assert (build["status"], build["assignees"]) == ("waiting", ["a"])
        assert (build["depends_on"], build["waits_on"]) == ([1], [1])


async def test_the_owner_sets_the_repo_and_refuses_one_without_a_path(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        bare = {"squad": "squad-1", "path": "", "landing": "merge to main"}
        refused = await client.post("/squads/repo", json=bare)
        assert (
            refused.status_code == 409 and "has no repo; give its path" in refused.text
        )

        repo = make_repo(tmp_path / "repo")
        given = {"squad": "squad-1", "path": str(repo), "landing": "merge into dev"}
        resp = await client.post("/squads/repo", json=given)
        assert resp.status_code == 200 and str(repo) in resp.text
        page = await page_of(client)
        assert (page["repo"], page["landing"]) == (str(repo), "merge into dev")


async def test_an_emptied_landing_note_is_cleared_and_an_absent_one_kept(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        repo = str(make_repo(tmp_path / "repo"))
        given = {"squad": "squad-1", "path": repo, "landing": "merge into dev"}
        assert (await client.post("/squads/repo", json=given)).status_code == 200

        kept = await client.post("/squads/repo", json={"squad": "squad-1"})
        assert kept.status_code == 200
        assert (await page_of(client))["landing"] == "merge into dev"

        emptied = {"squad": "squad-1", "path": repo, "landing": ""}
        assert (await client.post("/squads/repo", json=emptied)).status_code == 200
        page = await page_of(client)
        assert (page["repo"], page["landing"]) == (repo, None)


async def test_the_owner_sets_and_clears_a_spend_limit(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        set_it = {"squad": "squad-1", "limit": "5"}
        resp = await client.post("/squads/limit", json=set_it)
        assert resp.status_code == 200 and "limit set to $5.00" in resp.text
        assert (await page_of(client))["limit"] == 5.0

        bad = {"squad": "squad-1", "limit": "-1"}
        resp = await client.post("/squads/limit", json=bad)
        assert resp.status_code == 409 and "dollars above zero" in resp.text

        resp = await client.post(
            "/squads/limit", json={"squad": "squad-1", "limit": "off"}
        )
        assert resp.status_code == 200 and "has no spend limit" in resp.text
        assert (await page_of(client))["limit"] is None


async def test_the_owner_turns_members_talk_off_and_on(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        assert (await page_of(client))["members_talk"] is True

        off = {"squad": "squad-1", "talk": False}
        assert (await client.post("/squads/members-talk", json=off)).status_code == 200
        assert (await page_of(client))["members_talk"] is False
        said = {"squad": "squad-1", "text": "hi"}
        refused = await client.post("/squads/post", json=said)
        assert refused.status_code == 409 and "members talk is off" in refused.text

        unsaid = await client.post("/squads/members-talk", json={"squad": "squad-1"})
        assert unsaid.status_code == 409
        assert (await page_of(client))["members_talk"] is False

        on = {"squad": "squad-1", "talk": True}
        await client.post("/squads/members-talk", json=on)
        assert (await page_of(client))["members_talk"] is True


async def test_a_chat_with_others_joins_from_the_page_only_with_members_talk_off(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        await app.store.ensure_session(STRANGER, "imessage")
        add = {"squad": "squad-1", "session": STRANGER}
        refused = await client.post("/squads/add", json=add)
        assert refused.status_code == 409
        assert "can't be a member while" in refused.text

        await client.post(
            "/squads/members-talk", json={"squad": "squad-1", "talk": False}
        )
        assert (await page_of(client))["outside"] is False
        text = {"squad": "squad-1", "text": "Ship on Fridays.", "before": ""}
        await client.post("/squads/instructions", json=text)
        added = await client.post("/squads/add", json=add)
        assert added.status_code == 200 and added.text == SHARES_INSTRUCTIONS
        assert (await page_of(client))["outside"] is True

        on = {"squad": "squad-1", "talk": True}
        blocked = await client.post("/squads/members-talk", json=on)
        assert blocked.status_code == 409
        assert f"take {STRANGER} out of squad squad-1 first" in blocked.text
        assert (await page_of(client))["members_talk"] is False


def chosen_groups(page: dict[str, Any]) -> list[str]:
    """The permission groups the page shows as ticked, in its order."""
    return [group["name"] for group in page["permission_groups"] if group["chosen"]]


async def test_the_page_lists_the_permission_groups_and_ticks_the_squads(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        page = await page_of(client)
        names = [group["name"] for group in page["permission_groups"]]
        assert {"basic", "file-ops", "developer", "texting", "full"} <= set(names)
        assert chosen_groups(page) == []

        saved = {"squad": "squad-1", "groups": ["file-ops", "basic"]}
        resp = await client.post("/squads/permission-groups", json=saved)
        assert resp.status_code == 200
        assert chosen_groups(await page_of(client)) == ["basic", "file-ops"]


async def test_the_owner_saves_permission_groups_and_clears_them(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        basic = {"squad": "squad-1", "groups": ["basic"]}
        assert (
            await client.post("/squads/permission-groups", json=basic)
        ).status_code == 200
        assert chosen_groups(await page_of(client)) == ["basic"]

        cleared = {"squad": "squad-1", "groups": []}
        assert (
            await client.post("/squads/permission-groups", json=cleared)
        ).status_code == 200
        assert chosen_groups(await page_of(client)) == []


async def test_a_squad_page_names_the_default_and_a_new_member_gets_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(chief_home())  # the save writes the instance's config.yaml
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        page = await page_of(client)
        assert page["default_groups"] == [{"name": "developer", "missing": False}]

        # A group's save applies a hand edit of the default too.
        Path("config.yaml").write_text("new_member_groups: [gone]\n")
        notes = {"name": "notes", "was": "", "allow": ["read_file"], "deny": []}
        saved = await client.post(
            "/permission-groups/save", json=notes | {"before": None, "color": "teal"}
        )
        assert saved.status_code == 200, saved.text
        page = await page_of(client)
        assert page["default_groups"] == [{"name": "gone", "missing": True}]
        added = {"squad": "squad-1", "session": "b"}
        refused = await client.post("/squads/add", json=added)
        assert refused.status_code == 409 and "gone" in refused.text

        # The page's save reaches the squads with no restart.
        fixed = await client.post(
            "/permission-groups/new-members", json={"groups": ["basic"]}
        )
        assert fixed.status_code == 200
        page = await page_of(client)
        assert page["default_groups"] == [{"name": "basic", "missing": False}]
        assert (await client.post("/squads/add", json=added)).status_code == 200
        assert disk_settings("web:b") == {"tools": {"set": ["basic"]}}


async def test_permission_groups_must_be_a_list_of_usable_names_and_change_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        basic = {"squad": "squad-1", "groups": ["basic"]}
        await client.post("/squads/permission-groups", json=basic)
        bad_bodies = [
            {"squad": "squad-1"},
            {"squad": "squad-1", "groups": "basic"},
            {"squad": "squad-1", "groups": [5]},
            {"squad": "squad-1", "groups": [""]},
            {"squad": "squad-1", "groups": ["nosuch"]},
        ]
        for body in bad_bodies:
            resp = await client.post("/squads/permission-groups", json=body)
            assert resp.status_code == 409, body
        assert chosen_groups(await page_of(client)) == ["basic"]


async def test_after_a_save_a_new_member_gets_the_groups_and_the_old_ones_keep_theirs(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        basic = {"squad": "squad-1", "groups": ["basic"]}
        await client.post("/squads/permission-groups", json=basic)
        added = await client.post(
            "/squads/add", json={"squad": "squad-1", "session": "b"}
        )
        assert added.status_code == 200
        assert disk_settings("web:b") == {"tools": {"set": ["basic"]}}
        assert disk_settings("web:a") == {"tools": {"set": ["developer"]}}


async def test_a_stored_group_that_is_gone_is_marked_missing_and_refuses_a_new_member(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        await store_groups(app.engine, "squad-1", ["basic", "gone"])

        page = await page_of(client)
        assert {"name": "gone", "chosen": True, "missing": True} in page[
            "permission_groups"
        ]
        added = {"squad": "squad-1", "session": "b"}
        refused = await client.post("/squads/add", json=added)
        assert refused.status_code == 409 and "gone" in refused.text

        fixed = {"squad": "squad-1", "groups": ["basic"]}
        await client.post("/squads/permission-groups", json=fixed)
        names = [
            group["name"] for group in (await page_of(client))["permission_groups"]
        ]
        assert "gone" not in names
        assert (await client.post("/squads/add", json=added)).status_code == 200


async def test_the_owner_stops_and_resumes_a_squad_from_the_page(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (_, client, _frames):
        await made_squad(client)
        stopped = await client.post("/squads/stop", json={"squad": "squad-1"})
        assert stopped.status_code == 200
        assert (await page_of(client))["stopped"] is True

        resumed = await client.post("/squads/resume", json={"squad": "squad-1"})
        assert resumed.status_code == 200
        assert (await page_of(client))["stopped"] is False

        nobody = await client.post("/squads/stop", json={"squad": "nope"})
        assert nobody.status_code == 409 and "no squad called" in nobody.text


async def test_a_squad_at_its_limit_cannot_be_resumed_from_the_page(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        await client.post("/squads/limit", json={"squad": "squad-1", "limit": "2"})
        await client.post("/squads/stop", json={"squad": "squad-1"})
        factory = make_session_factory(app.engine)
        [squad] = await SquadStore(factory).all()
        await Budget(factory, cap_usd=0).record("web:a", 3.0, squad.key)

        refused = await client.post("/squads/resume", json={"squad": "squad-1"})
        assert refused.status_code == 409 and "is at its $2.00 limit" in refused.text
        assert (await page_of(client))["stopped"] is True


async def test_the_page_lists_the_squads_direct_messages_oldest_first(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        assert (await page_of(client))["direct"] == []
        seat = await app.dispatcher._manager.squads.seat("web:lead")
        assert seat is not None
        blind = Recipients(("web:a",), bcc=("web:z",))
        await app.store.save_mails(
            [
                direct_row("m-1", "web:lead", blind, "first", seat.key),
                direct_row(
                    "m-2", "web:a", Recipients(("web:lead",)), "second", seat.key
                ),
                direct_row("m-3", "web:z", Recipients(("web:a",)), "else", "other@0"),
            ]
        )
        page = await page_of(client)
        assert [
            {k: row[k] for k in ("from", "to", "cc", "bcc", "text")}
            for row in page["direct"]
        ] == [
            {
                "from": "web:lead",
                "to": ["web:a"],
                "cc": [],
                "bcc": ["web:z"],
                "text": "first",
            },
            {
                "from": "web:a",
                "to": ["web:lead"],
                "cc": [],
                "bcc": [],
                "text": "second",
            },
        ]
        assert page["direct_older"] is False
        assert page["direct"][0]["at"] > 0


async def test_the_page_reads_only_the_newest_direct_messages_its_limit_allows(
    tmp_path: Path, sock_path: Path
) -> None:
    async with web_cockpit(tmp_path, sock_path, chatter()) as (app, client, _frames):
        await made_squad(client)
        seat = await app.dispatcher._manager.squads.seat("web:lead")
        assert seat is not None
        to_a = Recipients(("web:a",))
        await app.store.save_mails(
            [direct_row(f"m-{n}", "web:lead", to_a, str(n), seat.key) for n in range(3)]
        )
        page = await page_of(client, posts="2")
        assert [row["text"] for row in page["direct"]] == ["1", "2"]
        assert page["direct_older"] is True
