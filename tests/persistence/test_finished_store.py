"""Finished sessions: a finish is saved whole or not at all, and outlives its squad."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import make_session_factory
from chief.persistence.finished import Finished
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.store import MessageStore
from chief.persistence.tasks import SquadTask


@pytest.fixture
def squads(engine: AsyncEngine) -> SquadStore:
    return SquadStore(make_session_factory(engine))


def mail(key: str) -> PeerMessageRow:
    return PeerMessageRow(
        id=key,
        sender="web:job",
        recipient="web:lead",
        text="the result",
        sender_label="peer",
        created_at=1.0,
    )


async def site(squads: SquadStore, store: MessageStore) -> Squad:
    """Squad ``site`` with the temporary ``web:job``, which has one task."""
    for thread in ("web:lead", "web:job", "web:b"):
        await store.ensure_session(thread, "web")
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.add_member(squad.id, "web:job", made=True, temporary=True)
    await squads.add_member(squad.id, "web:b", made=False)
    await squads.tasks.save(squad.id, [SquadTask(1, "job", assignees=("web:job",))])
    [stored] = await squads.all()
    return stored


async def test_a_finish_saves_its_row_tasks_mail_and_departure(
    squads: SquadStore, store: MessageStore
) -> None:
    squad = await site(squads, store)
    done = SquadTask(1, "job", status="done", result="ok", assignees=("web:job",))
    await squads.finished.finish(squad, "web:job", 5.0, [done], [mail("m1")])
    [stored] = await squads.all()
    assert list(stored.members) == ["web:b"]
    assert await squads.tasks.all(squad.id) == [done]
    assert [row.id for row in await store.unread_mail("web:lead")] == ["m1"]
    finished = Finished("web:job", squad.key, "site", "web:lead", 5.0)
    assert await squads.finished.all() == [finished]


async def test_a_finish_that_cannot_save_its_mail_saves_nothing(
    squads: SquadStore, store: MessageStore
) -> None:
    squad = await site(squads, store)
    done = SquadTask(1, "job", status="done", assignees=("web:job",))
    twice = [mail("m1"), mail("m1")]
    with pytest.raises(IntegrityError):
        await squads.finished.finish(squad, "web:job", 5.0, [done], twice)
    assert await squads.all() == [squad]
    [task] = await squads.tasks.all(squad.id)
    assert task.open
    assert await squads.finished.all() == []


async def test_a_finished_session_outlives_its_squad_and_goes_when_deleted(
    squads: SquadStore, store: MessageStore
) -> None:
    squad = await site(squads, store)
    await squads.finished.finish(squad, "web:job", 5.0, [], [])
    await squads.delete(squad.id)
    assert (await squads.finished.get("web:job")) is not None
    await store.delete_session("web:job")
    assert await squads.finished.get("web:job") is None
