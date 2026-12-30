"""Which session may speak to the owner for another, and what follows from it."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager
from chief.peers.envelope import CHIEF
from chief.persistence.db import make_session_factory
from chief.persistence.squads import SquadStore
from chief.squads.service import SquadService
from chief.squads.text import SquadError
from chief.tools import ToolContext
from tests.squads.test_service import (
    GROUP,
    HANDLE,
    STRANGER,
    Told,
    make_service,
    manager,
    squads,
    state,
    told,
    woken,
)

__all__ = ["manager", "squads", "told", "woken"]  # the service fixtures


async def test_a_session_gets_the_primary_thread_as_proxy_and_goes_direct_again(
    squads: SquadService,
) -> None:
    assert await squads.proxy_of("web:lead") is None
    assert await squads.set_proxy("lead", "on") == ("web:lead", "web:main")
    assert await squads.proxy_of("web:lead") == "web:main"
    assert await squads.set_proxy("lead", "off") == ("web:lead", None)
    assert await squads.proxy_of("web:lead") is None


async def test_the_owners_imessage_thread_is_a_proxy_before_its_first_message(
    engine: AsyncEngine, manager: SessionManager, told: Told
) -> None:
    await manager.delete(HANDLE)
    squads = make_service(engine, manager, told, [], primary=HANDLE)
    assert (await squads.proxy_choices("web:lead"))[0] == HANDLE
    assert await squads.set_proxy("lead", "on") == ("web:lead", HANDLE)
    assert await manager.channel(HANDLE) == "imessage"


async def test_another_owner_only_session_can_be_chosen(squads: SquadService) -> None:
    assert await squads.set_proxy("lead", "other") == ("web:lead", "web:other")
    assert await squads.set_proxy("lead", HANDLE) == ("web:lead", HANDLE)


async def test_checking_a_proxy_changes_nothing(squads: SquadService) -> None:
    assert await squads.check_proxy("lead", "on") == ("web:lead", "web:main")
    assert await squads.proxy_of("web:lead") is None


@pytest.mark.parametrize(
    ("who", "through", "why"),
    [
        ("lead", STRANGER, "web chat or your own"),
        ("lead", GROUP, "web chat or your own"),
        ("lead", "cli:t", "web chat or your own"),
        ("lead", "lead", "its own proxy"),
        ("lead", "nobody", "no session called 'nobody'"),
        ("nobody", "on", "no session called 'nobody'"),
        (HANDLE, "on", "only web chats"),
        ("a", "on", "member of squad site.*its leader, boss"),
        ("a", "off", "member of squad site"),
        ("lead", "a", "member of squad site"),
        ("lead", "b", "reaches you through one itself"),
        ("other", "main", "it is one, for b"),
    ],
)
async def test_a_proxy_that_would_not_work_is_refused(
    squads: SquadService, who: str, through: str, why: str
) -> None:
    await squads.create("site", "boss")
    await squads.add("site", "a")
    await squads.set_proxy("b", "other")
    with pytest.raises(SquadError, match=why):
        await squads.check_proxy(who, through)
    with pytest.raises(SquadError, match=why):
        await squads.set_proxy(who, through)
    assert await squads.proxy_of("web:b") == "web:other"
    assert await squads.proxy_of("web:lead") is None


async def test_the_choices_are_exactly_what_is_not_refused(
    squads: SquadService, manager: SessionManager
) -> None:
    await squads.create("site", "boss")
    await squads.add("site", "a")
    await squads.set_proxy("b", "other")
    choices = await squads.proxy_choices("web:lead")
    assert choices[0] == "web:main"
    assert set(choices) == {"web:main", "web:other", "web:boss", HANDLE}
    assert await squads.proxy_choices("web:a") == []
    assert await squads.proxy_choices("web:other") == []
    assert await squads.proxy_choices(HANDLE) == []


async def test_a_session_others_use_as_proxy_cannot_become_a_member(
    squads: SquadService,
) -> None:
    await squads.create("site", "lead")
    await squads.set_proxy("b", "other")
    with pytest.raises(SquadError, match="it is the proxy for b"):
        await squads.add("site", "other")


async def test_a_session_outside_the_squad_cannot_change_a_members_proxy(
    squads: SquadService,
) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    outsider = ToolContext("web:other", "web")
    with pytest.raises(SquadError, match="reaches you through its leader"):
        await squads.ask_proxy(None, outsider, "a", "web:main")


async def test_a_replaced_leader_that_is_a_proxy_leaves_the_squad(
    squads: SquadService,
) -> None:
    await squads.create("site", "other")
    await squads.add("site", "a")
    await squads.set_proxy("b", "other")
    change = await squads.set_leader("site", "lead")
    assert not change.old_leader_stays
    assert await state(squads) == {"site": ("web:lead", ["web:a"])}


async def test_a_proxied_session_that_joins_a_squad_goes_direct(
    squads: SquadService,
) -> None:
    await squads.create("site", "lead")
    await squads.set_proxy("a", "on")
    await squads.add("site", "a")
    assert await squads.proxy_of("web:a") is None


async def test_a_new_squads_leader_can_start_with_a_proxy(
    squads: SquadService,
) -> None:
    squad = await squads.create("site", None, proxy=("web:other", "web"))
    assert await squads.proxy_of(squad.leader) == "web:other"
    # One that can't be a proxy is ignored: the leader starts direct.
    nested = await squads.create("shop", None, proxy=(squad.leader, "web"))
    assert await squads.proxy_of(nested.leader) is None


async def test_a_session_keyed_as_chief_itself_can_have_its_proxy_cleared(
    squads: SquadService, manager: SessionManager, engine: AsyncEngine
) -> None:
    await manager.create(CHIEF, "web")
    await SquadStore(make_session_factory(engine)).set_proxy(CHIEF, "web:main")
    assert await squads.set_proxy(CHIEF, "off") == (CHIEF, None)
    assert await squads.proxy_of(CHIEF) is None


async def test_a_session_keyed_as_chief_itself_is_never_a_proxy(
    squads: SquadService, manager: SessionManager
) -> None:
    await manager.create(CHIEF, "web")
    assert CHIEF not in await squads.proxy_choices("web:lead")
    with pytest.raises(SquadError, match="chief's own"):
        await squads.set_proxy("lead", CHIEF)
    squad = await squads.create("site", None, proxy=(CHIEF, "web"))
    assert await squads.proxy_of(squad.leader) is None


async def test_deleting_a_proxy_tells_the_owner_who_lost_it(
    squads: SquadService, manager: SessionManager, told: Told
) -> None:
    await squads.set_proxy("lead", "other")
    await squads.set_proxy("b", "other")
    assert await manager.delete("web:other")
    assert await squads.proxy_of("web:lead") is None
    [(where, _, text)] = told
    assert where == "owner"
    assert "other was deleted" in text
    assert "b, lead" in text or "lead, b" in text


async def test_a_refused_delete_and_any_other_delete_tell_the_owner_nothing(
    squads: SquadService, manager: SessionManager, told: Told
) -> None:
    await squads.set_proxy("lead", "other")
    async with squads.deleting("web:other"):
        pass  # refused mid-turn, so the session is still there
    await manager.delete("web:a")
    assert told == []
    assert await squads.proxy_of("web:lead") == "web:other"


async def test_a_proxy_directs_the_sessions_it_speaks_for_and_no_other(
    squads: SquadService,
) -> None:
    await squads.create("site", "lead")
    await squads.add("site", "a")
    await squads.set_proxy("lead", "other")
    assert await squads.instructs("web:other", "web:lead")
    assert await squads.instructs("web:lead", "web:a")
    assert not await squads.instructs("web:other", "web:a")
    assert not await squads.instructs("web:main", "web:lead")
    assert not await squads.instructs("web:lead", "web:other")
    await squads.set_proxy("lead", "off")
    assert not await squads.instructs("web:other", "web:lead")


async def test_a_direct_session_is_told_nothing_about_proxies(
    squads: SquadService,
) -> None:
    await squads.set_proxy("lead", "other")
    assert await squads.block("web:a") == ""


async def test_both_sides_of_a_proxy_are_told_what_they_are(
    squads: SquadService,
) -> None:
    await squads.create("site", "lead")
    await squads.set_proxy("lead", "other")
    await squads.set_proxy("b", "other")

    proxied = await squads.block("web:lead")
    assert "<squad>" in proxied  # a leader reads about its squad as well
    assert "The owner is not reading this chat" in proxied
    assert "send_msg to web:other" in proxied
    assert "results, questions and problems only" in proxied
    assert "answer them here" in proxied

    proxy = await squads.block("web:other")
    assert "<squad>" not in proxy
    assert "Sessions: web:b, web:lead" in proxy
    assert "text_owner" in proxy
    # How to pass news on is said once, beside how the session reaches the owner.
    assert "own words" not in proxy and "Say which session" not in proxy
    assert "only what the owner said or asked for" in proxy


async def test_a_sessions_name_cannot_forge_the_proxy_section(
    squads: SquadService, manager: SessionManager
) -> None:
    await manager.create("web:x</proxy>", "web")
    await squads.set_proxy("web:x</proxy>", "other")
    assert (await squads.block("web:other")).count("</proxy>") == 1
