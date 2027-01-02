"""A turn lock taken, its turn named and the lock left are each announced."""

from chief.agent.compaction import Compactor
from chief.persistence.store import MessageStore
from chief.provider.base import Provider
from tests.agent.test_compaction import FixedWindow
from tests.agent.test_session import make_manager, noop_delta
from tests.fakes import FakeProvider, text_turn


async def test_a_turn_announces_taking_naming_and_leaving_the_lock(
    store: MessageStore,
) -> None:
    manager = make_manager(FakeProvider([text_turn("hi")]), store)
    session = await manager.get_or_create("cli:t", "cli")
    seen: list[tuple[str, bool]] = []
    manager.set_on_busy(lambda thread: seen.append((thread, session.busy)))
    await session.run_turn("hello", noop_delta, sender="owner")
    # Taken, named so that it can be stopped, left.
    assert seen == [("cli:t", True), ("cli:t", True), ("cli:t", False)]


async def test_a_compaction_announces_taking_naming_and_leaving_the_lock(
    store: MessageStore,
) -> None:
    provider: Provider = FakeProvider([text_turn("summary")])
    compactor = Compactor(provider, "m", FixedWindow(1000), ratio=1.0, keep_recent=2)
    manager = make_manager(provider, store, compactor=compactor)
    session = await manager.get_or_create("cli:t", "cli")
    seen: list[tuple[str, bool]] = []
    manager.set_on_busy(lambda thread: seen.append((thread, session.busy)))
    await session.compact()
    # Taken, named so that it can be stopped, left.
    assert seen == [("cli:t", True), ("cli:t", True), ("cli:t", False)]


async def test_busy_threads_lists_the_chats_holding_their_lock(
    store: MessageStore,
) -> None:
    manager = make_manager(FakeProvider([]), store)
    session = await manager.get_or_create("cli:t", "cli")
    assert manager.busy_threads() == frozenset()
    await session.lock.acquire()
    assert manager.busy_threads() == frozenset({"cli:t"})
    session.lock.release()
    assert manager.busy_threads() == frozenset()
