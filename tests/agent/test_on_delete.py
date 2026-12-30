"""A delete tells its listeners; a clear does not, the chat is still there."""

from chief.persistence.store import MessageStore
from tests.agent.test_session_tools import make_registry


async def test_a_delete_calls_the_delete_listeners_and_a_clear_does_not(
    store: MessageStore,
) -> None:
    _, manager = make_registry(store)
    deleted: list[str] = []
    manager.set_on_delete(deleted.append)
    await manager.get_or_create("web:a", "web")

    assert await manager.clear("web:a")
    assert deleted == []

    assert await manager.delete("web:a")
    assert deleted == ["web:a"]
