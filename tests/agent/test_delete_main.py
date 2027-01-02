"""Main can never be deleted: one check, which every surface shares."""

import asyncio
from pathlib import Path

import pytest

from chief.agent.manager import VerifiedError
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.tool_sets import ToolSets
from chief.agent.wipe_card import WIPE_RULE, session_wipe_rule
from chief.gate import OwnerCard
from chief.owner import deletable
from chief.persistence.store import MessageStore
from chief.tools import ToolContext
from tests.agent.test_session_tools import CTX, call, make_registry
from tests.agent.test_wipe_card import no_rows
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import owner, running
from tests.squads.test_squad_cards import cards
from tests.squads.test_squad_tool import results

MAIN = "web:main"
SAID = [{"role": "user", "content": "hi"}]
STAYS = "Main can never be deleted"
REFUSED = f"error: '{MAIN}' can't be deleted: {STAYS}"

guarded_or_not = pytest.mark.parametrize("guarded", [True, False])


async def _main(store: MessageStore, guarded: bool) -> None:
    await store.ensure_session(MAIN, "web")
    await store.append(MAIN, SAID)
    await store.set_shielded(MAIN, guarded)


def test_every_chat_but_main_is_deletable() -> None:
    for thread in ("web:a", "+15551234567", "cli:home"):
        assert deletable(thread)
    assert not deletable(MAIN)


@guarded_or_not
async def test_the_manager_never_deletes_main(
    store: MessageStore, guarded: bool
) -> None:
    await _main(store, guarded)
    _, manager = make_registry(store)
    with pytest.raises(DeleteRefusedError, match=f"^{STAYS}$"):
        await manager.delete(MAIN)
    assert await store.load(MAIN) == SAID


async def test_the_store_itself_refuses_to_delete_main(store: MessageStore) -> None:
    await _main(store, guarded=False)
    with pytest.raises(ValueError, match=f"^{STAYS}$"):
        await store.delete_session(MAIN)
    assert await store.load(MAIN) == SAID


@pytest.mark.parametrize("flag", ["set_shielded", "set_verified"])
async def test_nobody_switches_mains_protection_off(
    store: MessageStore, flag: str
) -> None:
    await _main(store, guarded=True)
    await store.set_verified(MAIN, True)
    _, manager = make_registry(store)
    with pytest.raises(VerifiedError, match="^Main is always guarded and verified$"):
        await getattr(manager, flag)(MAIN, False)
    assert await store.shielded(MAIN) and await store.verified(MAIN)
    assert await getattr(manager, flag)(MAIN, True)


@guarded_or_not
@pytest.mark.parametrize("caller", [CTX, ToolContext(thread_key=MAIN, channel="web")])
async def test_the_agents_tool_refuses_main_whoever_calls_it(
    store: MessageStore, caller: ToolContext, guarded: bool
) -> None:
    await _main(store, guarded)
    registry, _ = make_registry(store)
    assert await registry.dispatch(call("delete", thread_key=MAIN), caller) == REFUSED
    assert await store.load(MAIN) == SAID


async def test_a_delete_of_main_is_never_carded_but_a_clear_still_is(
    store: MessageStore,
) -> None:
    await _main(store, guarded=False)
    _, manager = make_registry(store)
    rule = session_wipe_rule(manager, no_rows, ToolSets(manager.files), list)
    assert await rule(call("delete", thread_key=MAIN), CTX) is None
    assert await rule(call("clear", thread_key=MAIN), CTX) == OwnerCard(WIPE_RULE)


@guarded_or_not
async def test_an_agent_that_deletes_main_is_told_why_and_no_card_is_raised(
    tmp_path: Path, sock_path: Path, guarded: bool
) -> None:
    delete = tool_turn("session", {"action": "delete", "thread_key": MAIN})
    provider = FakeProvider([delete, text_turn("it refused")])
    async with running(tmp_path, sock_path, provider) as (app, _, _web):
        await _main(app.store, guarded)
        # A card would hold the turn open until the owner answered it.
        turn = asyncio.create_task(
            app.dispatcher.handle(owner("web", "web:other", "delete Main"))
        )
        await asyncio.wait({turn}, timeout=5)
        assert cards(app) == []
        await turn
        assert await results(app, "web:other") == [REFUSED]
        assert await app.store.channel(MAIN) == "web"
