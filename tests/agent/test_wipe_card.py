"""When an agent's delete or clear of an unguarded session needs the owner's card."""

from chief.agent.manager import SessionManager
from chief.agent.wipe_card import WIPE_RULE, session_wipe_rule
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY, ToolCall
from chief.tools import ToolContext, ToolRegistry
from tests.fakes import FakeProvider

AGENT = ToolContext(thread_key="web:agent", channel="web")


def make_manager(store: MessageStore) -> SessionManager:
    return SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
    )


def session_call(action: str, thread: str) -> ToolCall:
    args = {"action": action, "thread_key": thread}
    return ToolCall(id="1", name="session", arguments=args)


async def test_an_agent_may_wipe_a_session_it_made_the_owner_never_typed_in(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) is None
    assert await rule(session_call("clear", "web:mine"), AGENT) is None


async def test_the_owner_typing_in_a_session_makes_its_wipe_a_card(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    owner_says = {"role": "user", "content": "hi", SENDER_KEY: "owner"}
    await store.append("web:mine", [owner_says])
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WIPE_RULE


async def test_a_session_nobody_recorded_as_made_is_carded(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:old", "web")
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:old"), AGENT) == WIPE_RULE


async def test_a_session_another_agent_made_is_carded(store: MessageStore) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:someone-else")
    rule = session_wipe_rule(manager)
    assert await rule(session_call("clear", "web:mine"), AGENT) == WIPE_RULE


async def test_a_guarded_session_gets_no_card_because_the_wipe_is_refused(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    await manager.set_shielded("web:mine", True)
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) is None


async def test_only_a_wipe_of_an_existing_session_is_considered(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:missing"), AGENT) is None
    assert await rule(session_call("list", "web:missing"), AGENT) is None
    other = ToolCall(id="1", name="shell", arguments={"action": "delete"})
    assert await rule(other, AGENT) is None


async def test_a_recycled_name_does_not_inherit_the_right_to_wipe(
    store: MessageStore,
) -> None:
    manager = make_manager(store)
    await store.ensure_session("web:agent", "web")
    await store.ensure_session("web:mine", "web")
    await manager.set_made_by("web:mine", "web:agent")
    await manager.delete("web:agent", actor="owner")
    await store.ensure_session("web:agent", "web")
    rule = session_wipe_rule(manager)
    assert await rule(session_call("delete", "web:mine"), AGENT) == WIPE_RULE
