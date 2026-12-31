"""Squad rows: what is stored, and what goes with a deleted session."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.peers.envelope import direct_row
from chief.persistence.db import make_session_factory
from chief.persistence.models import SquadMemberRow, SquadRow
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore
from chief.recipients import Recipients


@pytest.fixture
def squads(engine: AsyncEngine) -> SquadStore:
    return SquadStore(make_session_factory(engine))


async def test_a_new_squad_has_no_members_and_persists(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=True)
    assert await squads.all() == [squad]
    assert (squad.name, squad.leader, squad.leader_made) == ("site", "web:lead", True)
    assert squad.members == {}


async def test_a_new_squad_is_running_and_stopped_round_trips(
    squads: SquadStore,
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    assert squad.stopped is False
    await squads.set_stopped(squad.id, True)
    [stored] = await squads.all()
    assert stored.stopped is True
    await squads.set_stopped(squad.id, False)
    [stored] = await squads.all()
    assert stored.stopped is False


async def test_a_squad_from_before_the_stopped_column_is_running(
    engine: AsyncEngine, squads: SquadStore
) -> None:
    # _reconcile_columns adds the column as NULL to an existing squads table.
    async with make_session_factory(engine)() as db:
        db.add(SquadRow(name="old", leader="web:lead", leader_made=False, stopped=None))
        await db.commit()
    [squad] = await squads.all()
    assert squad.stopped is False


async def test_the_chat_a_squad_was_made_from_round_trips(squads: SquadStore) -> None:
    made = await squads.insert("site", "web:lead", made=True, origin="web:chat")
    assert made.origin == "web:chat"
    plain = await squads.insert("shop", "web:boss", made=False)
    assert plain.origin is None
    assert await squads.all() == [made, plain]


async def test_members_keep_their_join_order_and_made_mark(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.add_member(squad.id, "web:z", made=True)
    await squads.add_member(squad.id, "web:a", made=False)
    [stored] = await squads.all()
    assert list(stored.members.items()) == [("web:z", True), ("web:a", False)]


async def test_a_placed_member_keeps_its_place_and_a_new_one_joins_last(
    squads: SquadStore,
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    for thread in ("web:a", "web:b", "web:c"):
        await squads.add_member(squad.id, thread, made=False)

    async def after(thread: str, before: str | None) -> list[str]:
        [stored] = await squads.all()
        await squads.place_member(stored, thread, before)
        [stored] = await squads.all()
        return list(stored.members)

    assert await after("web:c", "web:a") == ["web:c", "web:a", "web:b"]
    assert await after("web:c", "web:b") == ["web:a", "web:c", "web:b"]
    assert await after("web:a", None) == ["web:c", "web:b", "web:a"]
    await squads.add_member(squad.id, "web:0", made=False)
    [stored] = await squads.all()
    assert list(stored.members) == ["web:c", "web:b", "web:a", "web:0"]


async def test_deleting_sessions_empties_then_drops_the_squad(
    squads: SquadStore, store: MessageStore
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    for thread in ("web:a", "web:b"):
        await store.ensure_session(thread, "web")
        await squads.add_member(squad.id, thread, made=False)
    await store.delete_session("web:a")
    assert [list(s.members) for s in await squads.all()] == [["web:b"]]
    await store.delete_session("web:b")
    assert await squads.all() == []


async def test_deleting_the_leader_of_an_empty_squad_drops_it(
    squads: SquadStore, store: MessageStore
) -> None:
    await store.ensure_session("web:lead", "web")
    await squads.insert("site", "web:lead", made=False)
    await store.delete_session("web:lead")
    assert await squads.all() == []


async def test_a_new_leader_swaps_places_with_a_demoted_one(
    squads: SquadStore,
) -> None:
    squad = await squads.insert("site", "web:old", made=True)
    await squads.add_member(squad.id, "web:new", made=False)
    await squads.set_leader(squad, "web:new", made=False, demote=True)
    [stored] = await squads.all()
    assert (stored.leader, stored.leader_made) == ("web:new", False)
    assert stored.members == {"web:old": True}


async def test_a_new_leader_can_replace_one_that_leaves(squads: SquadStore) -> None:
    squad = await squads.insert("site", "+1555", made=False)
    await squads.add_member(squad.id, "web:a", made=False)
    await squads.set_leader(squad, "web:new", made=True, demote=False)
    [stored] = await squads.all()
    assert (stored.leader, stored.leader_made) == ("web:new", True)
    assert stored.members == {"web:a": False}


async def test_rename_and_delete(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.add_member(squad.id, "web:a", made=False)
    await squads.rename(squad.id, "shop")
    assert [s.name for s in await squads.all()] == ["shop"]
    await squads.delete(squad.id)
    assert await squads.all() == []
    # The member row went too: the session can join another squad.
    other = await squads.insert("b", "web:lead", made=False)
    await squads.add_member(other.id, "web:a", made=False)


async def test_each_write_notifies_once_and_the_notice_follows_its_commit(
    engine: AsyncEngine,
) -> None:
    seen: list[int] = []
    squads = SquadStore(make_session_factory(engine), lambda: seen.append(0))

    squad = await squads.insert("site", "web:lead", made=False)
    assert len(seen) == 1
    await squads.add_member(squad.id, "web:a", made=False)
    await squads.rename(squad.id, "site2")
    await squads.set_leader(squad, "web:a", made=False, demote=True)
    await squads.remove("web:lead")
    await squads.delete(squad.id)
    assert len(seen) == 6


async def test_a_member_given_at_insert_joins_the_new_squad(
    squads: SquadStore,
) -> None:
    squad = await squads.insert("site", "web:lead", made=True, member=("web:a", False))
    assert squad.members == {"web:a": False}
    [stored] = await squads.all()
    assert stored.members == {"web:a": False}


async def test_a_squad_limit_round_trips_and_clears(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    assert squad.limit_usd is None
    await squads.set_limit(squad.id, 5.0)
    [stored] = await squads.all()
    assert stored.limit_usd == 5.0
    await squads.set_limit(squad.id, None)
    [stored] = await squads.all()
    assert stored.limit_usd is None


async def test_set_stopped_reports_only_a_change(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    assert await squads.set_stopped(squad.id, True) is True
    assert await squads.set_stopped(squad.id, True) is False
    assert await squads.set_stopped(squad.id, False) is True
    assert await squads.set_stopped(squad.id, False) is False


async def test_a_temporary_member_reads_back_until_it_is_made_leader(
    squads: SquadStore,
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.add_member(squad.id, "web:a", made=True, temporary=True)
    await squads.add_member(squad.id, "web:b", made=True)
    [stored] = await squads.all()
    assert stored.temporary == {"web:a"} == squads.temporary
    await squads.set_leader(stored, "web:a", made=True, demote=True)
    [stored] = await squads.all()
    assert stored.temporary == set() == squads.temporary


async def test_a_member_from_before_the_temporary_column_is_ordinary(
    engine: AsyncEngine, squads: SquadStore
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    async with make_session_factory(engine)() as db:
        db.add(SquadMemberRow(thread_key="web:a", squad_id=squad.id, temporary=None))
        await db.commit()
    [stored] = await squads.all()
    assert (list(stored.members), stored.temporary) == (["web:a"], set())


async def test_all_names_every_leader_and_member_as_inside(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.add_member(squad.id, "web:a", made=False)
    assert squads.inside == frozenset()
    await squads.all()
    assert squads.inside == {"web:lead", "web:a"}


async def test_deleting_a_squad_deletes_its_direct_log(
    squads: SquadStore, store: MessageStore
) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await store.save_mails(
        [direct_row("m-1", "web:lead", Recipients(("web:a",)), "hi", squad.key)]
    )
    await squads.delete(squad.id)
    assert await store.direct_log(squad.key, 10) == ([], False)


async def test_members_talk_defaults_on_and_round_trips(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    assert squad.members_isolated is False
    await squads.set_members_talk(squad.id, False)
    [stored] = await squads.all()
    assert stored.members_isolated is True
    assert squads.isolated == {"web:lead"}
    await squads.set_members_talk(squad.id, True)
    [stored] = await squads.all()
    assert stored.members_isolated is False
    assert squads.isolated == frozenset()


async def test_a_squad_from_before_the_members_talk_column_talks(
    engine: AsyncEngine, squads: SquadStore
) -> None:
    async with make_session_factory(engine)() as db:
        db.add(
            SquadRow(
                name="old", leader="web:lead", leader_made=False, members_talk=None
            )
        )
        await db.commit()
    [squad] = await squads.all()
    assert squad.members_isolated is False


async def test_a_new_squad_has_no_permission_groups(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    assert squad.permission_groups == ()


async def test_permission_groups_round_trip(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.set_permission_groups({squad.id: ["basic", "file-ops"]})
    [stored] = await squads.all()
    assert stored.permission_groups == ("basic", "file-ops")


async def test_setting_no_permission_groups_clears_them(squads: SquadStore) -> None:
    squad = await squads.insert("site", "web:lead", made=False)
    await squads.set_permission_groups({squad.id: ["basic"]})
    await squads.set_permission_groups({squad.id: []})
    [stored] = await squads.all()
    assert stored.permission_groups == ()


async def test_a_squad_row_without_permission_groups_has_none(
    engine: AsyncEngine, squads: SquadStore
) -> None:
    async with make_session_factory(engine)() as db:
        db.add(
            SquadRow(
                name="old", leader="web:lead", leader_made=False, permission_groups=None
            )
        )
        await db.commit()
    [squad] = await squads.all()
    assert squad.permission_groups == ()
