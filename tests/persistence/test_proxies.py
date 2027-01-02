"""Which session speaks to the owner for which, as stored."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import init_schema, make_engine, make_session_factory
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore


@pytest.fixture
async def squads(engine: AsyncEngine, store: MessageStore) -> SquadStore:
    for thread in ("web:main", "web:lead", "web:a"):
        await store.ensure_session(thread, "web")
    return SquadStore(make_session_factory(engine))


async def test_a_proxy_is_stored_until_it_is_cleared(
    squads: SquadStore, engine: AsyncEngine
) -> None:
    assert await squads.proxies() == {}
    await squads.set_proxy("web:lead", "web:main")
    again = SquadStore(make_session_factory(engine))
    assert await again.proxies() == {"web:lead": "web:main"}
    await squads.set_proxy("web:lead", None)
    assert await again.proxies() == {}


async def test_setting_a_proxy_announces_the_change(engine: AsyncEngine) -> None:
    changes: list[None] = []
    squads = SquadStore(make_session_factory(engine), lambda: changes.append(None))
    await squads.set_proxy("web:lead", "web:main")
    assert len(changes) == 1


@pytest.mark.parametrize("how", ["created with", "added", "demoted"])
async def test_a_session_that_becomes_a_member_loses_its_proxy(
    squads: SquadStore, how: str
) -> None:
    await squads.set_proxy("web:a", "web:main")
    if how == "created with":
        await squads.insert("site", "web:lead", False, ("web:a", False))
    elif how == "added":
        squad = await squads.insert("site", "web:lead", made=False)
        await squads.add_member(squad.id, "web:a", made=False)
    else:
        squad = await squads.insert("site", "web:a", made=False)
        await squads.set_leader(squad, "web:lead", made=False, demote=True)
    assert await squads.proxies() == {}


async def test_deleting_the_proxy_clears_it_and_wiping_it_does_not(
    squads: SquadStore, store: MessageStore
) -> None:
    await squads.set_proxy("web:lead", "web:helper")
    await store.clear("web:helper")
    assert await squads.proxies() == {"web:lead": "web:helper"}
    await store.delete_session("web:helper")
    assert await squads.proxies() == {}


async def test_a_database_from_before_proxies_gains_the_setting(
    tmp_path: Path,
) -> None:
    engine = make_engine(tmp_path / "legacy.db")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE sessions (thread_key VARCHAR NOT NULL PRIMARY KEY, "
                "channel VARCHAR NOT NULL, created_at DATETIME NOT NULL)"
            )
        )
        await conn.execute(
            text("INSERT INTO sessions VALUES ('web:lead', 'web', '2026-01-01')")
        )
    await init_schema(engine)
    squads = SquadStore(make_session_factory(engine))
    await squads.set_proxy("web:lead", "web:main")
    assert await squads.proxies() == {"web:lead": "web:main"}
    await engine.dispose()
