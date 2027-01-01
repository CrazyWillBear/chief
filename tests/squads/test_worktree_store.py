"""Worktree rows, and the repo columns an older database gains."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_session_factory
from chief.persistence.squads import SquadStore
from chief.persistence.worktrees import Worktree, WorktreeStore


@pytest.fixture
def squads(engine: AsyncEngine) -> SquadStore:
    return SquadStore(make_session_factory(engine))


@pytest.fixture
def worktrees(engine: AsyncEngine) -> WorktreeStore:
    return WorktreeStore(make_session_factory(engine))


async def test_a_worktree_shows_on_its_squad_until_dropped(
    squads: SquadStore, worktrees: WorktreeStore
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.set_repo(squad.id, "/repo", "merge into dev")
    made = Worktree("web:a", squad.key, "web:lead", "/repo", "/w/a", "squad/site/a")
    await worktrees.add(made)
    [stored] = await squads.all()
    assert (stored.repo, stored.landing) == ("/repo", "merge into dev")
    assert stored.worktrees == {"web:a": made}
    await worktrees.set_leader(squad.key, "web:b")
    assert [w.leader for w in await worktrees.all()] == ["web:b"]
    await worktrees.drop(made)
    assert await worktrees.all() == []


async def test_a_later_squad_of_the_same_name_inherits_no_worktree(
    squads: SquadStore, worktrees: WorktreeStore
) -> None:
    old = await squads.insert("site", "web:lead", made=False)
    await worktrees.add(Worktree("web:a", old.key, "web:lead", "/r", "/w/a", "b"))
    await squads.delete(old.id)
    new = await squads.insert("site", "web:lead", made=False)
    assert new.id != old.id
    [stored] = await squads.all()
    assert stored.worktrees == {}


async def test_an_older_database_gains_the_repo_columns(
    engine: AsyncEngine, squads: SquadStore
) -> None:
    await squads.insert("site", "web:lead", made=False)
    async with engine.begin() as conn:
        for column in ("repo", "landing"):
            await conn.execute(text(f"ALTER TABLE squads DROP COLUMN {column}"))
        await conn.execute(text("PRAGMA user_version = 0"))  # from before versions
    await init_schema(engine)
    [stored] = await squads.all()
    assert (stored.name, stored.repo, stored.landing) == ("site", None, None)


async def test_a_session_may_have_a_worktree_in_each_of_two_squads(
    worktrees: WorktreeStore,
) -> None:
    old = Worktree("web:a", "1@x", "web:lead", "/r", "/w/one/a", "squad/one/a")
    new = Worktree("web:a", "2@y", "web:boss", "/r", "/w/two/a", "squad/two/a")
    await worktrees.add(old)
    await worktrees.add(new)
    await worktrees.drop(old)
    assert await worktrees.all() == [new]
