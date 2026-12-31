"""The sidebar's saved order: what a move stores, undoes and outlives."""

from datetime import datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.db import make_session_factory
from chief.persistence.sidebar import SidebarOrder, merged
from chief.persistence.squads import SquadStore
from chief.persistence.store import MessageStore


@pytest.fixture
def order(engine: AsyncEngine) -> SidebarOrder:
    return SidebarOrder(make_session_factory(engine))


async def test_nothing_is_arranged_until_the_first_move(order: SidebarOrder) -> None:
    assert await order.read() == []


async def test_the_first_move_saves_what_was_on_screen(order: SidebarOrder) -> None:
    was, now = await order.move(["c"], "a", ["a", "b", "c"])
    assert (was, now) == ([], ["c", "a", "b"])
    assert await order.read() == ["c", "a", "b"]


async def test_a_move_before_nothing_goes_last(order: SidebarOrder) -> None:
    assert (await order.move(["a"], None, ["a", "b", "c"]))[1] == ["b", "c", "a"]


async def test_a_squad_moves_with_its_leaders_key(order: SidebarOrder) -> None:
    _, now = await order.move(["1@x", "lead"], "a", ["a", "1@x", "lead", "b"])
    assert now == ["1@x", "lead", "a", "b"]


async def test_a_move_keeps_what_another_page_arranged(order: SidebarOrder) -> None:
    await order.move(["c"], "a", ["a", "b", "c"])
    # This page has not heard of that move yet.
    _, now = await order.move(["b"], "a", ["a", "b", "c"])
    assert now == ["c", "b", "a"]


def test_a_missing_key_lands_above_the_one_it_shows_above() -> None:
    assert merged(["b", "a"], ["new", "b", "a"]) == ["new", "b", "a"]
    assert merged(["b", "a"], ["b", "new", "a"]) == ["b", "new", "a"]
    assert merged(["b", "gone", "a"], ["b", "a", "new"]) == ["b", "gone", "a", "new"]


async def test_undo_restores_the_order_even_to_nothing(order: SidebarOrder) -> None:
    was, now = await order.move(["b"], "a", ["a", "b"])
    assert await order.restore(was, now)
    assert await order.read() == []


async def test_undo_is_refused_once_the_order_has_moved_on(order: SidebarOrder) -> None:
    was, now = await order.move(["b"], "a", ["a", "b"])
    await order.move(["a"], "b", ["b", "a"])
    assert not await order.restore(was, now)
    assert await order.read() == ["a", "b"]


async def test_the_order_outlives_a_restart(
    order: SidebarOrder, engine: AsyncEngine
) -> None:
    await order.move(["b"], "a", ["a", "b"])
    assert await SidebarOrder(make_session_factory(engine)).read() == ["b", "a"]


async def test_a_deleted_chats_place_goes_so_its_name_starts_afresh(
    order: SidebarOrder, store: MessageStore
) -> None:
    await store.ensure_session("web:a", "web")
    await order.move(["web:b"], "web:a", ["web:a", "web:b"])
    await store.delete_session("web:a")
    assert await order.read() == ["web:b"]


async def test_a_listed_session_says_when_it_was_made(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    [row] = await store.list_sessions()
    assert datetime.fromisoformat(row["created"])
    assert await store.channels() == {"web:a": "web"}


async def test_a_new_squad_is_saved_beside_its_leader(
    order: SidebarOrder, engine: AsyncEngine
) -> None:
    """Its own place, so a change of leader leaves it where it was."""
    squads = SquadStore(make_session_factory(engine))
    await order.move(["b"], "a", ["a", "b", "c"])
    crew = await squads.insert("crew", "a", False, ("c", False))
    assert await order.read() == ["b", crew.key, "a", "c"]


async def test_a_new_squad_whose_leader_has_no_place_goes_on_top_with_it(
    order: SidebarOrder, engine: AsyncEngine
) -> None:
    squads = SquadStore(make_session_factory(engine))
    await order.move(["b"], "a", ["a", "b"])
    crew = await squads.insert("crew", "new", False)
    assert await order.read() == [crew.key, "new", "b", "a"]


async def test_a_new_squad_saves_no_place_while_nothing_is_arranged(
    order: SidebarOrder, engine: AsyncEngine
) -> None:
    await SquadStore(make_session_factory(engine)).insert("crew", "a", False)
    assert await order.read() == []


def test_adding_many_shown_keys_takes_time_in_proportion_to_them() -> None:
    compared = 0

    class Key(str):
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            nonlocal compared
            compared += 1
            return str.__eq__(self, other)

    shown: list[str] = [Key(n) for n in range(400)]
    stored: list[str] = [Key(n) for n in range(0, 400, 2)]
    assert merged(stored, shown) == shown
    assert compared < 10 * len(shown)
