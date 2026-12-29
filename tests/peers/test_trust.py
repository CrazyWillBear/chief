"""Who a message between sessions is stored as coming from."""

from chief.adapters.base import LEAD, PEER, SYSTEM
from chief.agent.squad_link import NoSquads
from chief.hooks.context import SquadSeat
from chief.peers.trust import label_for, stores_as_lead
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolContext


def on_web(channel: str, _thread: str) -> bool:
    """Tell whether a surface reaches only the owner: web does, iMessage does not."""
    return channel == "web"


async def test_a_verified_session_speaks_as_the_lead(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    label = await label_for(store, on_web, NoSquads(), "web:a", "web:b")
    assert label == PEER
    await store.set_verified("web:a", True)
    label = await label_for(store, on_web, NoSquads(), "web:a", "web:b")
    assert label == LEAD


async def test_a_verified_session_off_the_owners_surfaces_is_still_system(
    store: MessageStore,
) -> None:
    await store.ensure_session("+15550000002", "imessage")
    await store.set_verified("+15550000002", True)
    label = await label_for(store, on_web, NoSquads(), "+15550000002", "web:b")
    assert label == SYSTEM


class Leads(NoSquads):
    """A link in which every thread is in one squad and leads its members."""

    async def seat(self, thread_key: str) -> SquadSeat:
        return SquadSeat(key="s1", name="s", leader="web:b", origin="web:b")

    async def instructs(self, caller: str, target: str) -> bool:
        return True


async def test_a_send_stores_as_lead_only_from_a_verified_session(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    call = ToolCall(id="1", name="send_msg", arguments={"to": "web:b", "text": "hi"})
    context = ToolContext("web:a", "web")
    assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
    await store.set_verified("web:a", True)
    assert await stores_as_lead(store, on_web, NoSquads(), call, context)


async def test_a_send_to_a_subagent_or_nobody_is_not_a_lead_message(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.set_verified("web:a", True)
    context = ToolContext("web:a", "web")
    to_sub = ToolCall(id="1", name="send_msg", arguments={"to": "sub:web:a:x"})
    no_to = ToolCall(id="2", name="send_msg", arguments={"text": "hi"})
    assert not await stores_as_lead(store, on_web, NoSquads(), to_sub, context)
    assert not await stores_as_lead(store, on_web, NoSquads(), no_to, context)


async def test_a_squad_add_stores_as_lead_when_the_adder_leads(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:c", "web")
    call = ToolCall(
        id="1", name="squad", arguments={"action": "add", "session": "web:c"}
    )
    context = ToolContext("web:a", "web")
    assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
    assert await stores_as_lead(store, on_web, Leads(), call, context)


async def test_a_squad_remove_stores_nothing(store: MessageStore) -> None:
    await store.set_verified("web:a", True)
    call = ToolCall(
        id="1", name="squad", arguments={"action": "remove", "session": "web:c"}
    )
    assert not await stores_as_lead(
        store, on_web, Leads(), call, ToolContext("web:a", "web")
    )


async def test_a_squad_board_write_stores_as_lead_inside_a_squad(
    store: MessageStore,
) -> None:
    call = ToolCall(id="1", name="squad_task", arguments={"action": "finish"})
    context = ToolContext("web:a", "web")
    assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
    assert await stores_as_lead(store, on_web, Leads(), call, context)


async def test_a_schedule_or_monitor_aimed_at_a_session_stores_as_lead_if_verified(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    context = ToolContext("web:a", "web")
    for name in ("schedule", "monitor"):
        call = ToolCall(id="1", name=name, arguments={"target_session": "web:b"})
        assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
        await store.set_verified("web:a", True)
        assert await stores_as_lead(store, on_web, NoSquads(), call, context)
        await store.set_verified("web:a", False)
