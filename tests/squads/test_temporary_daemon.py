"""Temporary sessions through the real daemon: made, finished, killed, gone.

Only the model and the device transports are fakes.
"""

import asyncio
import json
import time
from pathlib import Path

from chief.adapters.base import SYSTEM, Message
from chief.boot.app import App
from chief.provider.base import ProviderEvent
from chief.recipients import Recipients
from chief.squads.cleanup import KEEP_SECONDS
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import called, killed, mail_in, rebooted
from tests.squads.test_board_daemon import LEAD, A, settled, turn
from tests.squads.test_repo_git import commit
from tests.squads.test_squad_daemon import on_web, squad_of_two, state
from tests.squads.test_squad_tool import (
    answer,
    next_card,
    results,
)
from tests.squads.test_tasks_daemon import tool
from tests.squads.test_worktree_daemon import daemon, instance, make_site, repo
from tests.subagents.test_subagents_async import (
    AGENT_MD,
    SPAWN_PASSES,
    SUB_PROMPT,
    spawn,
)

__all__ = ["instance", "repo"]  # fixtures

JOB = "web:job"
IS_JOB = "You are temporary"
IS_LEAD = "Your role: leader"
IS_A = "Your role: member"  # after IS_JOB, which web:job's prompt also has
ADD = {"action": "add", "session": "job", "message": "count", "temporary": True}
BY_OWNER = "/squad add site job --temporary --message count"
OK = [text_turn("ok") for _ in range(6)]


def add_job() -> list[ProviderEvent]:
    return tool_turn("squad", ADD)


def finish(result: str = "42 files") -> list[ProviderEvent]:
    return tool_turn("finish", {"result": result})


def provider_for(**scripts: list[list[ProviderEvent]]) -> FakeProvider:
    provider = FakeProvider([])
    provider.route(IS_JOB, scripts.get("job", []))
    provider.route(IS_LEAD, scripts.get("lead", OK))
    provider.route(IS_A, scripts.get("a", OK))
    return provider


def calls_of(provider: FakeProvider, marker: str) -> int:
    return sum(marker in json.dumps(c, default=str) for c in provider.calls)


async def reports(app: App) -> list[str]:
    """What the leader has read from web:job, or from chief about it."""
    return [
        str(m["content"])
        for m in await mail_in(app, LEAD)
        if "job" in str(m["content"])
    ]


async def lead_goes(app: App) -> None:
    """Run the leader's turn whole, then web:job's, then whatever that sets off."""
    app.dispatcher.hold([JOB])
    await app.dispatcher.handle(Message("web", SYSTEM, LEAD, "go"))
    app.dispatcher.release(JOB)
    await settled(app)


async def reported(app: App, words: str) -> str:
    """Wait until the leader has read web:job's result, holding ``words``."""
    async with asyncio.timeout(5):
        while not (found := [r for r in await reports(app) if words in r]):
            await asyncio.sleep(0.01)
    await settled(app)
    [report] = found
    return report


async def test_a_temporary_session_does_its_job_and_its_result_wakes_the_leader(
    tmp_path: Path, sock_path: Path
) -> None:
    lead = [add_job(), *OK[:2], tool_turn("squad", {**ADD, "session": "job2"}), *OK]
    provider = provider_for(lead=lead, job=[finish(), finish()])
    async with squad_of_two(tmp_path, sock_path, provider, squads_max_members=2) as app:
        await lead_goes(app)
        [report] = await reports(app)
        assert "42 files" in report and "stopped" not in report
        assert calls_of(provider, IS_JOB) == 1  # nothing after the finish
        assert calls_of(provider, IS_LEAD) == 3  # added it, replied, read the result
        assert await state(app) == {"site": (LEAD, [A])}
        # Its place is free again: the owner is not asked about another.
        await turn(app, LEAD)
        assert len(await reports(app)) == 2
        assert "has finished its job" in await on_web(app, "hello", JOB)
        assert "has finished its job" in await on_web(app, "/squad add site job")
        assert calls_of(provider, IS_JOB) == 2


async def test_only_the_temporary_session_is_offered_finish(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(lead=[add_job(), *OK], job=[finish()])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await lead_goes(app)
        await turn(app, A)
        for call, specs in zip(provider.calls, provider.tool_specs, strict=True):
            offered = "finish" in {spec.name for spec in specs}
            assert offered == (IS_JOB in str(call[0]["content"]))


async def test_its_task_is_done_with_the_result_and_its_dependent_is_woken(
    tmp_path: Path, sock_path: Path
) -> None:
    lead = [
        add_job(),
        tool("create", name="count", assignees=[JOB]),
        tool("create", name="check", assignees=[A], depends_on=[1]),
        *OK,
    ]
    provider = provider_for(lead=lead, job=[finish()])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await lead_goes(app)
        results_in, go = [str(m["content"]) for m in await mail_in(app, A)]
        assert "42 files" in results_in and "Task #2 is ready" in go
        [report] = [r for r in await reports(app) if "42 files" in r]
        assert "#1 is now done. #2 is ready; woken: a." in report


async def test_a_death_after_the_finish_loses_nothing_and_repeats_nothing(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(job=[finish()])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        app.dispatcher.hold([LEAD])  # it dies before the leader reads the result
        await on_web(app, BY_OWNER, "web:elsewhere")
        async with asyncio.timeout(5):
            while not await app.store.unread_mail(LEAD):
                await asyncio.sleep(0.01)
        left = killed(tmp_path, "dead")
        app.dispatcher.release(LEAD)

    second = provider_for()
    async with rebooted(left, sock_path, second) as app:
        await settled(app)
        [report] = await reports(app)
        assert "42 files" in report
        assert calls_of(second, IS_JOB) == 0 and calls_of(second, IS_LEAD) == 1
        assert await state(app) == {"site": (LEAD, [A])}


async def test_a_death_mid_job_is_carried_on_to_the_finish(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(IS_JOB, OK, hold=hold)
    provider.route(IS_LEAD, OK)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, BY_OWNER)
        await called(provider, IS_JOB)
        left = killed(tmp_path, "dead")
        hold.set()
        await settled(app)

    second = provider_for(job=[finish("7 files")])
    async with rebooted(left, sock_path, second) as app:
        await settled(app)
        [report] = await reports(app)
        assert "7 files" in report
        assert await state(app) == {"site": (LEAD, [A])}


async def test_one_that_stops_without_finishing_stays_and_its_leader_is_told(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(job=OK)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, BY_OWNER)  # the owner's job counts like the leader's
        await settled(app)
        [notice] = await reports(app)
        assert "Member web:job stopped: finished." in notice
        assert await state(app) == {"site": (LEAD, [A, JOB])}


async def test_a_finish_waits_for_an_open_card_and_says_which(
    tmp_path: Path, sock_path: Path
) -> None:
    write = tool_turn("write_file", {"path": "probe.txt", "content": "hi"})
    job = [write, finish("early"), text_turn("waiting"), finish("late")]
    provider = provider_for(job=job)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, BY_OWNER)
        card = await next_card(app, LEAD)
        await settled(app)
        refusal = (await results(app, JOB))[-1]
        assert "can't finish yet" in refusal and f"#{card}" in refusal
        assert JOB in (await state(app))["site"][1]
        answer(app, LEAD, f"no {card}")
        await reported(app, "late")
        assert JOB not in (await state(app))["site"][1]


async def test_finishing_ends_the_subagents_and_schedules_it_left_running(
    tmp_path: Path, sock_path: Path
) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "researcher.md").write_text(AGENT_MD)
    schedule = {"action": "create", "description": "d", "spec": "@every 9000"}
    provider = FakeProvider([])
    provider.route(SUB_PROMPT, OK, hold=asyncio.Event())  # it never ends by itself
    provider.route(
        IS_JOB,
        [
            spawn("SUB-GO"),
            tool_turn("schedule", {**schedule, "prompt": "again"}),
            finish(),
        ],
    )
    provider.route(IS_LEAD, OK)
    async with squad_of_two(
        tmp_path, sock_path, provider, agents_dir=tmp_path / "agents", **SPAWN_PASSES
    ) as app:
        assert app.peers is not None
        await on_web(app, BY_OWNER)
        await reported(app, "42 files")
        schedules = await app.cron_service.list_enabled()
        assert JOB not in [row.wake_thread for row in schedules]
        assert app.peers.pool.live(JOB) == []


async def test_unmerged_work_is_kept_and_a_clean_worktree_goes(
    instance: Path, repo: Path, sock_path: Path
) -> None:
    trees = instance / "worktrees" / "site"
    provider = provider_for(job=[OK[0], finish(), OK[0], finish()])
    async with daemon(instance, sock_path, provider) as app:
        await make_site(app, repo)
        for name in ("job", "tidy"):
            await on_web(app, f"/squad add site {name} --temporary --message go")
            await settled(app)
            assert (trees / name).is_dir()
            if name == "job":
                commit(trees / name)
            await turn(app, f"web:{name}")
        assert (trees / "job" / "new.txt").exists()
        assert not (trees / "tidy").exists()
        [kept] = [r for r in await reports(app) if "is kept" in r]
        assert str(trees / "job") in kept and "squad/site/job" in kept


async def test_the_daemon_deletes_the_chat_a_week_after_it_finished(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = provider_for(job=[finish()])
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        await on_web(app, BY_OWNER)
        await reported(app, "42 files")
        await on_web(app, "/squad delete site")
        await app.cleanup.tick(time.time() + KEEP_SECONDS - 60)
        assert await app.store.load(JOB) != []
        await app.cleanup.tick(time.time() + KEEP_SECONDS)
        assert await app.store.load(JOB) == []
        assert await app.store.channel(JOB) is None


async def test_a_message_that_lands_during_the_finish_call_is_read_first(
    tmp_path: Path, sock_path: Path
) -> None:
    hold = asyncio.Event()
    provider = FakeProvider([])
    provider.route(IS_JOB, [finish("early"), finish("late")], hold=hold)
    provider.route(IS_LEAD, OK)
    async with squad_of_two(tmp_path, sock_path, provider) as app:
        assert app.peers is not None
        await on_web(app, BY_OWNER)
        await called(provider, IS_JOB)
        await app.peers.router.send(LEAD, Recipients((JOB,)), "COUNT-AGAIN")
        hold.set()
        await reported(app, "late")
        assert "unread messages" in (await results(app, JOB))[0]
        job_calls = [json.dumps(c) for c in provider.calls if IS_JOB in json.dumps(c)]
        assert ["COUNT-AGAIN" in call for call in job_calls] == [False, True]
        assert not [r for r in await reports(app) if "early" in r]
