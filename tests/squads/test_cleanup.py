"""Finished sessions are kept a week, tidied up after, then deleted."""

import pytest

from chief.cron.service import CronService
from chief.persistence.store import MessageStore
from chief.squads.cleanup import KEEP_SECONDS, FinishedCleanup
from chief.squads.service import SquadService
from tests.squads.test_service import manager, squads, told, woken

__all__ = ["manager", "squads", "told", "woken"]  # the service fixtures

DONE_AT = 1_000.0
JOBS = ("web:job", "web:later")


@pytest.fixture
async def finished(squads: SquadService) -> SquadService:
    """``web:job`` and ``web:later`` have finished, and their squad is gone."""
    await squads.create("site", "lead")
    [site] = await squads.all()
    for thread in JOBS:
        await squads._manager.create(thread, "web")
        await squads._store.add_member(site.id, thread, made=True, temporary=True)
    for after, thread in enumerate(JOBS):
        [site] = await squads.all()
        at = DONE_AT + after * 60
        await squads._store.finished.finish(site, thread, at, [], [])
    assert await squads.all() == []
    return squads


def cleanup(
    squads: SquadService, fails: str = "", owner: list[str] | None = None
) -> tuple[FinishedCleanup, list[str]]:
    tidied: list[str] = []
    notices = [] if owner is None else owner

    async def tell_owner(text: str) -> None:
        notices.append(text)

    async def tidy(thread_key: str) -> None:
        tidied.append(thread_key)
        if thread_key == fails:
            raise RuntimeError("database is locked")

    service = FinishedCleanup(squads._store.finished, squads._manager, tidy, tell_owner)
    return service, tidied


async def left(squads: SquadService) -> set[str]:
    rows = await squads._manager._store.list_sessions()
    return {row["thread"] for row in rows} & set(JOBS)


async def test_a_finished_session_is_deleted_after_seven_days(
    finished: SquadService,
) -> None:
    service, tidied = cleanup(finished)
    assert KEEP_SECONDS == 7 * 24 * 60 * 60
    await service.tick(DONE_AT + KEEP_SECONDS - 1)
    assert await left(finished) == set(JOBS)
    assert set(tidied) == set(JOBS)  # at every pass: a death may have skipped it
    await service.tick(DONE_AT + KEEP_SECONDS)
    assert await left(finished) == {"web:later"}
    assert await finished.finished() == {"web:later"}


async def test_a_busy_session_is_deleted_at_a_later_pass(
    finished: SquadService,
) -> None:
    service, _ = cleanup(finished)
    due = DONE_AT + 2 * KEEP_SECONDS
    session = await finished._manager.get_or_create("web:job", "web")
    async with session.lock:
        await service.tick(due)
    assert await left(finished) == {"web:job"}
    await service.tick(due)
    assert await left(finished) == set()


async def test_one_failure_does_not_hold_back_the_others(
    finished: SquadService,
) -> None:
    service, _ = cleanup(finished, fails="web:later")
    await service.tick(DONE_AT + 2 * KEEP_SECONDS)
    assert await left(finished) == {"web:later"}


async def test_a_guarded_session_is_kept_and_stays_listed_as_guarded(
    finished: SquadService, caplog: pytest.LogCaptureFixture
) -> None:
    service, _ = cleanup(finished)
    await finished._manager.set_shielded("web:job", True)
    await service.tick(DONE_AT + 2 * KEEP_SECONDS)
    assert await left(finished) == {"web:job"}
    assert await finished.finished() == {"web:job"}
    assert await finished.shielded("web:job")
    assert "failed" not in caplog.text  # it is no error, at any pass

    await finished._manager.set_shielded("web:job", False)
    await service.tick(DONE_AT + 2 * KEEP_SECONDS)
    assert await left(finished) == set()


async def test_the_owner_is_told_which_commands_the_cleanup_ended(
    finished: SquadService, cron: CronService
) -> None:
    command = await cron.create(
        description="backup",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:job",
        command="ls",
    )
    owner: list[str] = []
    service, _ = cleanup(finished, owner=owner)

    await service.tick(DONE_AT + 2 * KEEP_SECONDS)

    assert await left(finished) == set()
    assert await cron.list_enabled() == []
    # Nothing is said of web:later, which had none.
    assert owner == [
        "The finished session job is over a week old, so it was deleted.\n"
        "job's scheduled commands that ended:\n"
        f"#{command} [@every 60] backup -> runs `ls`"
    ]


async def test_a_session_deleted_by_the_cleanup_ends_its_schedules(
    finished: SquadService, store: MessageStore, cron: CronService
) -> None:
    await cron.create(
        description="digest",
        spec="@every 60",
        wake_channel="web",
        wake_thread="web:job",
        prompt="p",
    )
    service, _ = cleanup(finished)

    await service.tick(DONE_AT + KEEP_SECONDS)

    assert await left(finished) == {"web:later"}
    assert await store.schedules_of("web:job") == []
