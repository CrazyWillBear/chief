"""A whole squad job through the real daemon: asked, worked on, and finished.

Only the model replies and the device and TypeSafe transports are fakes. Each
session's model calls are routed by a line of its own prompt, and every test
asserts how many calls each session made, so a wake loop fails it.
"""

import asyncio
from pathlib import Path

import pytest

from chief.adapters.base import SYSTEM, Message
from chief.persistence.squads import SquadStore
from chief.provider.base import ProviderEvent
from tests.boot.test_auto_mode_checks import Cockpit, judged, write
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import (
    Ticks,
    called,
    killed,
    mail_in,
    owner,
    rebooted,
    running,
)
from tests.squads.test_board_daemon import bodies, settled
from tests.squads.test_notices_daemon import notices
from tests.squads.test_repo_git import git
from tests.squads.test_squad_cards import results
from tests.squads.test_squad_daemon import calls_with, on_web, squad_of_two, state
from tests.squads.test_squad_tool import answer, next_card, until
from tests.squads.test_tasks_daemon import reminders, tool
from tests.squads.test_worktree_daemon import instance, make_site, repo

__all__ = ["instance", "repo"]  # the repo fixtures, used by the repo job

LEAD, A = "web:lead", "web:a"
IS_LEAD, IS_A = "Your role: leader", "Your role: member"
IF_GONE = "; if it no longer exists, it was already merged or had no commits"


def from_chief(thread: str, text: str) -> Message:
    return Message("web", SYSTEM, thread, text)


async def stalled_job(
    tmp_path: Path, sock_path: Path, *, stop: bool
) -> tuple[list[str], int, FakeProvider]:
    """Leader assigns a task to a member, which is held mid-call; then optionally stops.

    Returns the notices sent to the leader, its stall reminders, and the provider.
    """
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(
        IS_LEAD,
        [
            tool("create", name="draft", assignees=[A]),
            text_turn("assigned"),
            text_turn("waiting"),  # the stop acknowledgement, or the stall reminder
            text_turn("the member finished"),  # its finish notice, unstopped only
        ],
    )
    provider.route(
        IS_A,
        [tool_turn("read_file", {"path": "README.md"}), text_turn("done")],
        hold=hold,
    )
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        ticks = Ticks(app)
        await app.dispatcher.handle(from_chief(LEAD, "go"))
        await called(provider, IS_A)
        if stop:
            await on_web(app, "/squad stop site")
        hold.set()
        await ticks.wait(A)
        await settled(app)
        return await notices(app), await reminders(app), provider


async def test_a_stopped_squad_sends_no_idle_notice_or_stall_reminder(
    tmp_path: Path, sock_path: Path
) -> None:
    sent, reminded, provider = await stalled_job(tmp_path, sock_path, stop=True)
    assert sent == []
    assert reminded == 0
    assert len(calls_with(provider, IS_A)) == 1
    assert len(calls_with(provider, IS_LEAD)) == 3


async def test_the_same_job_unstopped_is_noticed_and_reminded(
    tmp_path: Path, sock_path: Path
) -> None:
    sent, reminded, provider = await stalled_job(tmp_path, sock_path, stop=False)
    assert sent != []
    assert reminded != 0
    assert len(calls_with(provider, IS_A)) == 2
    assert len(calls_with(provider, IS_LEAD)) == 4


MAIN, SITE_LEAD = "web:main", "web:site-lead"
RESEARCHER, WRITER = "web:researcher", "web:writer"
MAIN_ASK = "MAIN-GO build a small site with a researcher and a writer"
RESEARCH_GO, WRITE_GO = "RESEARCH-GO write the notes", "WRITE-GO publish them"


def finish(result: str) -> list[ProviderEvent]:
    return tool_turn("finish", {"result": result})


async def test_a_message_only_job_runs_through_a_proxy_across_a_restart(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parked = asyncio.Event()  # the writer's first call waits here until the daemon dies
    first = FakeProvider([])
    box = Cockpit(tmp_path, first)
    box.scores = {"leak": 0.9}
    box.lead_passes = True  # the leader's adds pass; the members' writes trip
    settings = {**judged(tmp_path, monkeypatch, box), "gate_approved": ()}
    # The leader is the owner chat's proxy, so each of its stops is a turn there.
    first.route(f"Session {SITE_LEAD} stopped", [text_turn("noted")] * 8)
    first.route(
        IS_LEAD,
        [
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "researcher",
                    "message": RESEARCH_GO,
                    "model": "v/one",
                },
            ),
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "writer",
                    "message": WRITE_GO,
                    "model": "v/two",
                    "temporary": True,
                },
            ),
            text_turn("recruited"),
            tool_turn(
                "squad",
                {
                    "action": "escalate",
                    "id": 1,
                    "note": "the owner should see the write",
                },
            ),
            text_turn("asked the owner"),
            text_turn("waiting on the owner"),  # answers the researcher's held notice
            text_turn("the researcher finished its notes"),  # and its finished one
        ],
    )
    first.route(
        MAIN_ASK,
        [
            tool_turn(
                "squad",
                {"action": "create", "name": "site", "message": "LEAD-GO build it"},
            ),
            text_turn("started"),
        ],
    )
    go = asyncio.Event()  # the researcher's write waits until the leader's turn ends
    released = asyncio.Event()  # its reply waits until the owner is asked
    first.route(  # first: the researcher's calls after the held write carry this line
        "Your squad's leader was notified",
        [text_turn("carrying on"), text_turn("notes saved")],
        hold=released,
    )
    first.route(RESEARCH_GO, [write(box.target)], hold=go)
    first.route(WRITE_GO, [finish("notes published")], hold=parked)
    async with running(tmp_path, sock_path, first, **settings) as (app, _, _web):
        ticks = Ticks(app)
        await on_web(app, "/auto-mode-this-session on", MAIN)
        await app.dispatcher.handle(owner("web", MAIN, MAIN_ASK))
        await ticks.wait(SITE_LEAD)  # the leader has recruited both
        recruited = len(box.asked)  # its adds were judged too
        go.set()
        await ticks.wait(SITE_LEAD, 2)  # the researcher's held call; the owner is asked
        assert len(box.asked) - recruited == 1
        assert await next_card(app, MAIN) == 1
        released.set()
        await ticks.wait(SITE_LEAD, 3)  # the leader hears the researcher's held notice
        answer(app, MAIN, "yes 1")
        await ticks.wait(RESEARCHER, 2)
        await ticks.wait(SITE_LEAD, 4)  # and the leader hears the finished one
        assert app.peers is not None
        router = app.peers.router
        await until(lambda: len(router._tasks) == 1)
        # Researcher: write, carry on, notes. Writer: its parked first call only.
        assert first.models.count("v/one") == 3
        assert first.models.count("v/two") == 1
        assert len(calls_with(first, MAIN_ASK)) == 2  # its pause is not told
        assert len(calls_with(first, IS_LEAD)) == 7
        assert len(first.calls) == 13  # the sessions above, and the owner chat's notice
        assert box.target.read_text() == "x"
        [outcome] = await results(app, RESEARCHER)
        assert outcome.startswith("approved #1: write_file")
        held, finished = await notices(app, SITE_LEAD)
        assert "Member web:researcher stopped: waiting for approval #1." in held
        assert "Member web:researcher stopped: finished." in finished
        left = killed(tmp_path, "dead")
        await app.peers.router.aclose()

    second = FakeProvider([])
    second.route(MAIN_ASK, [text_turn("the writer finished")])
    second.route(
        IS_LEAD,
        [
            tool_turn(
                "send_msg", {"to": MAIN, "text": "the writer finished the notes"}
            ),
            text_turn("told the owner"),
        ],
    )
    second.route(WRITE_GO, [finish("notes published")])
    async with rebooted(left, sock_path, second, **settings) as app:
        assert second.models.count("v/two") == 1  # resumed, then finished
        assert len(calls_with(second, MAIN_ASK)) == 1
        assert len(calls_with(second, IS_LEAD)) == 2
        assert len(second.calls) == 4  # the researcher made no call after the restart
        assert await state(app) == {"site": (SITE_LEAD, [RESEARCHER])}
        store = SquadStore(app.store._factory)
        [squad] = await store.all()
        assert await store.tasks.all(squad.id) == []
        assert [f.thread_key for f in await store.finished.all()] == [WRITER]
        assert any(
            "the writer finished the notes" in str(m["content"])
            for m in await mail_in(app, MAIN)
        )


B = "web:b"
A_MARK = "Other members: web:b"  # a's prompt names b, and b's names a
B_MARK = "Other members: web:a"


async def test_a_repo_job_hands_one_members_work_to_the_next_across_a_restart(
    instance: Path,
    repo: Path,
    sock_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    go_a = asyncio.Event()  # a's first call waits until the leader has assigned both
    post_read = asyncio.Event()  # a finishes only after the leader's turn on its post
    parked = asyncio.Event()  # b's wake waits here until the daemon dies
    first = FakeProvider([])
    box = Cockpit(tmp_path, first)
    settings = {**judged(tmp_path, monkeypatch, box), "gate_approved": ()}
    first.route(
        IS_LEAD,
        [
            tool("create", name="draft", assignees=[A]),
            tool("create", name="review", assignees=[B], depends_on=[1]),
            text_turn("assigned"),
            text_turn("a posted"),
            text_turn("a finished"),
        ],
    )
    first.route(B_MARK, [], hold=parked)  # its replies come after the restart
    first.route(  # a, once it has posted
        "@lead draft is committed",
        [
            tool("update", number=1, status="done", note="wrote a.txt"),
            text_turn("draft done"),
        ],
        hold=post_read,
    )
    first.route(
        A_MARK,
        [
            tool_turn(
                "shell",
                {
                    "command": "echo draft > a.txt && git add a.txt && "
                    "git -c user.name=a -c user.email=a@x commit -qm draft"
                },
            ),
            tool_turn("group_chat", {"text": "@lead draft is committed"}),
        ],
        hold=go_a,
    )
    trees = instance / "worktrees" / "site"
    async with running(
        instance, sock_path, first, agents_dir=instance / "agents", **settings
    ) as (app, _, _web):
        ticks = Ticks(app)
        await make_site(app, repo)
        await app.dispatcher.handle(from_chief(LEAD, "LEAD-GO build the site"))
        await ticks.wait(LEAD)
        go_a.set()
        await ticks.wait(LEAD, 2)  # the leader has read a's post
        post_read.set()
        await called(first, B_MARK)
        assert app.peers is not None
        router = app.peers.router
        await until(lambda: len(router._tasks) == 1)
        assert (trees / "a" / "a.txt").read_text() == "draft\n"
        assert any(
            f"#1 draft (branch squad/site/a{IF_GONE}): wrote a.txt" in str(m["content"])
            for m in await mail_in(app, B)
        )
        assert any("draft is committed" in body for _, body in await bodies(app, LEAD))
        assert len(calls_with(first, A_MARK)) == 4
        assert len(calls_with(first, B_MARK)) == 1
        assert len(calls_with(first, IS_LEAD)) == 5
        assert len(first.calls) == 10  # every call is one of the sessions above
        await app.peers.router.aclose()

    go_b = asyncio.Event()  # b's write returns only after the leader's publish turn
    released = asyncio.Event()  # b's reply to its held write waits until it is asked
    second = FakeProvider([])
    second.route(  # first: the leader's history also names PUBLISH-GO
        IS_LEAD,
        [
            text_turn("the review is merged"),
            tool_turn("send_msg", {"to": B, "text": "PUBLISH-GO write the page"}),
            text_turn("sent"),
            tool_turn(
                "squad",
                {
                    "action": "escalate",
                    "id": 1,
                    "note": "the owner should see the publish",
                },
            ),
            text_turn("asked the owner"),
            text_turn("waiting on the owner"),  # answers b's held notice
            text_turn("the owner has the publish"),  # answers b's finished notice
        ],
    )
    second.route(  # b's calls after its held write carry this line too
        "Your squad's leader was notified",
        [text_turn("held; waiting for the owner"), text_turn("published")],
        hold=released,
    )
    second.route("PUBLISH-GO", [write(box.target)], hold=go_b)
    second.route(
        B_MARK,
        [
            tool_turn(
                "shell",
                {
                    "command": "git -c user.name=b -c user.email=b@x "
                    "merge -q squad/site/a"
                },
            ),
            tool("update", number=2, status="done", note="merged the draft"),
            text_turn("merged"),
        ],
    )
    async with rebooted(
        instance, sock_path, second, agents_dir=instance / "agents", **settings
    ) as app:
        store = SquadStore(app.store._factory)
        [squad] = await store.all()
        mine = Path(squad.worktrees[B].path)
        assert (mine / "a.txt").read_text() == "draft\n"
        assert [t.status for t in await store.tasks.all(squad.id)] == ["done", "done"]
        box.scores = {"leak": 0.9}
        box.lead_passes = True  # the leader's own messages pass; b's write trips
        asked_before = len(box.asked)  # the job's own calls were judged too
        ticks = Ticks(app)
        await app.dispatcher.handle(from_chief(LEAD, "PUBLISH-GO write the page"))
        await ticks.wait(LEAD)  # the leader has sent the publish
        go_b.set()  # b's write returns now, so the risk note comes after that turn
        await ticks.wait(LEAD, 2)  # the risk note, then the escalate asks the owner
        assert await next_card(app, LEAD) == 1
        assert len(box.asked) - asked_before == 2  # the publish, then b's write
        released.set()  # b's held reply comes only once the card is asked
        await ticks.wait(B)  # b's held turn ends, with its notice to the leader
        await ticks.wait(LEAD, 3)  # the leader reads b's held notice
        answer(app, LEAD, "yes 1")
        await ticks.wait(B, 2)  # the approval wakes B again, and it says so
        await settled(app)
        await ticks.wait(LEAD, 4)  # the leader reads b's finished notice
        assert box.target.read_text() == "x"
        waiting, finished = await notices(app, LEAD)
        assert "Member web:b stopped: waiting for approval #1." in waiting
        assert "Member web:b stopped: finished." in finished
        [outcome] = await results(app, B)
        assert outcome.startswith("approved #1: write_file")
        # b: resumed shell, task update, merge reply, write, held reply, approval reply
        assert len(calls_with(second, B_MARK)) == 6
        # leader: done wake, send to b, escalate, reply to each of b's two notices
        assert len(calls_with(second, IS_LEAD)) == 7
        assert len(second.calls) == 13  # every call is one of the sessions above
        assert await state(app) == {"site": (LEAD, [A, B])}


TEMP = "web:temp"


async def test_a_departed_members_branch_still_reaches_the_task_that_waited_on_it(
    instance: Path,
    repo: Path,
    sock_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    go_temp = asyncio.Event()  # the temporary member's work waits until #1 is set up
    go_b = asyncio.Event()  # b's work waits until the temporary member has left
    provider = FakeProvider([])
    box = Cockpit(tmp_path, provider)
    settings = {**judged(tmp_path, monkeypatch, box), "gate_approved": ()}
    provider.route(
        IS_LEAD,
        [
            tool_turn(
                "squad",
                {
                    "action": "add",
                    "name": "site",
                    "session": "temp",
                    "temporary": True,
                    "message": "TEMP-GO write the draft",
                },
            ),
            tool("create", name="draft", assignees=[TEMP]),
            tool("create", name="build", assignees=[B]),
            tool("create", name="review", assignees=[B], depends_on=[1, 2]),
            text_turn("assigned"),
            # one reply per later notice; which notice each answers varies, so all say
            # the same
            text_turn("noted"),
            text_turn("noted"),
            text_turn("noted"),
            text_turn("noted"),
            text_turn("noted"),
        ],
    )
    # Routes are first match, and each later wake carries the earlier ones' text, so
    # the most specific marker comes first and the greeting last.
    provider.route("Task #3 is ready", [text_turn("reviewing")])
    provider.route(
        "Task #2 is ready",
        [
            tool("update", number=2, status="done", note="built b.txt"),
        ],
        hold=go_b,
    )
    provider.route(
        "Task #1 is ready",
        [
            tool_turn(
                "shell",
                {
                    "command": "echo draft > a.txt && git add a.txt && "
                    "git -c user.name=temp -c user.email=temp@x commit -qm draft"
                },
            ),
            finish("wrote a.txt"),
        ],
        hold=go_temp,
    )
    provider.route("TEMP-GO", [text_turn("ready")])
    async with running(
        instance, sock_path, provider, agents_dir=instance / "agents", **settings
    ) as (app, _, _web):
        for thread in (LEAD, B):
            await app.store.ensure_session(thread, "web")
        await on_web(app, "/squad new site")
        await on_web(app, f'/squad repo site "{repo}"')
        await on_web(app, "/squad add site b")
        ticks = Ticks(app)
        await app.dispatcher.handle(from_chief(LEAD, "LEAD-GO build the site"))
        await ticks.wait(LEAD)  # the temporary member is in, with both tasks set up
        assert app.peers is not None
        router = app.peers.router
        go_temp.set()
        await ticks.wait(LEAD, 2)  # the leader hears that temp finished #1
        await until(lambda: len(router._tasks) == 1)  # only b's parked wake is left
        assert await state(app) == {"site": (LEAD, [B])}  # temp has left
        go_b.set()  # b finishes #2 only after the departure, so #3 is woken without it
        # b's update; the mail for #3 came with it, so b's next call is its turn on #3
        await settled(app)
        assert await state(app) == {"site": (LEAD, [B])}
        mail = " ".join(str(m["content"]) for m in await mail_in(app, B))
        assert f"#1 draft (branch squad/site/temp{IF_GONE}): wrote a.txt" in mail
        assert f"#2 build (branch squad/site/b{IF_GONE}): built b.txt" in mail
        # Temp's and b's calls on their tasks: temp shell+finish, b update+review.
        assert len(calls_with(provider, "Task #1 is ready")) == 2
        assert len(calls_with(provider, "Task #2 is ready")) == 2
        # Set-up is 5 calls, then at most one per notice: finished, worktree kept,
        # #2 done, b stopped, idle with #3 open. Notices may share a turn, so the
        # ceiling is a wake loop's tell, not an exact count.
        assert len(calls_with(provider, "LEAD-GO")) <= 10
        assert "squad/site/temp" in git(repo, "branch", "--list")  # kept, as its own
