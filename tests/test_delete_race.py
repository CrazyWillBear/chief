"""A chat deleted under a turn or a waiting message takes nothing more from either."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from chief.adapters.base import Message
from chief.agent.restart_gate import NullTicket
from chief.agent.session import ChatDeletedError, Session
from chief.approval_tools import outcome_pair
from chief.autocompact_command import set_chat_limit
from chief.cron.firing import Firing
from chief.dispatch import Dispatcher
from chief.gate_outcomes import Outcome
from chief.persistence.db import make_session_factory
from chief.persistence.models import ScheduleRow
from chief.persistence.store import MessageStore
from tests.fakes import FakeProvider, text_turn
from tests.test_dispatch import RecordingAdapter, make_manager


class Hold:
    """Stops the first call of a patched step until the test lets it go."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    def around(
        self, step: Callable[..., Awaitable[Any]] | None = None
    ) -> Callable[..., Awaitable[Any]]:
        """Run ``step``, then hold: its answer is from before whatever comes next."""

        async def held(*args: Any, **kwargs: Any) -> Any:
            result = await step(*args, **kwargs) if step else None
            if not self.reached.is_set():
                self.reached.set()
                await self.go.wait()
            return result

        return held


class Ticket(NullTicket):
    ended = False

    def done(self) -> None:
        self.ended = True


def message(text: str = "hi") -> Message:
    return Message("cli", "owner", "cli:t", text)


def rig(store: MessageStore) -> tuple[Dispatcher, FakeProvider, RecordingAdapter]:
    provider = FakeProvider([text_turn("one"), text_turn("two")])
    dispatcher = Dispatcher(make_manager(provider, store))
    adapter = RecordingAdapter()
    dispatcher.register(adapter)
    return dispatcher, provider, adapter


async def nothing_left(store: MessageStore) -> None:
    assert await store.channel("cli:t") is None
    assert await store.load("cli:t") == []


async def delete_at(
    dispatcher: Dispatcher, hold: Hold, work: Awaitable[object]
) -> None:
    """Run ``work`` up to ``hold``, delete its chat, then let it finish."""
    running = asyncio.ensure_future(work)
    await hold.reached.wait()
    assert await dispatcher._manager.delete("cli:t")
    hold.go.set()
    await running


async def test_a_turn_holding_a_deleted_chats_session_does_nothing(
    store: MessageStore,
) -> None:
    dispatcher, provider, adapter = rig(store)
    hold = Hold()
    # After the turn got its session, before it takes the thread's lock.
    dispatcher.set_on_start(hold.around())
    ticket = Ticket()

    await delete_at(dispatcher, hold, dispatcher.handle(message(), ticket=ticket))

    await nothing_left(store)
    assert provider.calls == [] and adapter.sent == []
    assert ticket.ended


async def test_a_new_chat_of_the_same_name_gets_nothing_from_the_old_turn(
    store: MessageStore,
) -> None:
    dispatcher, provider, _ = rig(store)
    hold = Hold()
    dispatcher.set_on_start(hold.around())
    old = asyncio.ensure_future(dispatcher.handle(message("old")))
    await hold.reached.wait()
    assert await dispatcher._manager.delete("cli:t")

    await dispatcher.handle(message("new"))
    hold.go.set()
    await old

    stored = [m["content"] for m in await store.load("cli:t")]
    assert stored[-1] == "one" and "old" not in str(stored)
    assert len(provider.calls) == 1


async def test_a_message_waiting_to_run_does_not_remake_its_deleted_chat(
    store: MessageStore,
) -> None:
    dispatcher, provider, _ = rig(store)
    await dispatcher._manager.get_or_create("cli:t", "cli")
    ran: list[str] = []

    async def run(sent: Message) -> None:
        ran.append(sent.text)

    dispatcher.set_commands(type("Commands", (), {"run": staticmethod(run)})())
    dispatcher.hold(["cli:t"])  # as the boot holds a thread it is resuming
    ticket = Ticket()
    waiting = asyncio.ensure_future(
        dispatcher.handle(message("/model x"), ticket=ticket)
    )
    await asyncio.sleep(0)
    assert await dispatcher._manager.delete("cli:t")
    dispatcher.release("cli:t")
    await waiting

    await nothing_left(store)
    assert ran == [] and provider.calls == [] and ticket.ended

    await dispatcher.handle(message("later"))  # sent after the delete
    assert ran == ["later"] and len(provider.calls) == 1


async def test_a_mail_wake_that_raced_the_delete_makes_no_chat(
    store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, provider, _ = rig(store)
    await dispatcher._manager.get_or_create("cli:t", "cli")
    hold = Hold()

    async def owed(thread_key: str) -> bool:
        return True

    monkeypatch.setattr(store, "owes_wake", hold.around(owed))

    await delete_at(dispatcher, hold, dispatcher.wake_mail("cli", "cli:t"))

    await nothing_left(store)
    assert provider.calls == []


async def test_a_resume_wake_that_raced_the_delete_makes_no_chat(
    store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, provider, _ = rig(store)
    await dispatcher._manager.get_or_create("cli:t", "cli")
    hold = Hold()
    monkeypatch.setattr(
        dispatcher._manager, "channel", hold.around(dispatcher._manager.channel)
    )

    await delete_at(dispatcher, hold, dispatcher.wake_owed("cli", "cli:t"))

    await nothing_left(store)
    assert provider.calls == []


async def test_a_cards_outcome_that_raced_the_delete_stores_nothing(
    store: MessageStore, monkeypatch: Any
) -> None:
    pairs = outcome_pair(1, Outcome("approved", "approved #1: done"))
    # Held before it has a session, then held with one.
    for name in ("channel", "stream_policy"):
        dispatcher, provider, _ = rig(store)
        await dispatcher._manager.get_or_create("cli:t", "cli")
        hold = Hold()
        monkeypatch.setattr(
            dispatcher._manager,
            name,
            hold.around(getattr(dispatcher._manager, name)),
        )

        await delete_at(
            dispatcher, hold, dispatcher.deliver_outcome("cli", "cli:t", pairs)
        )

        await nothing_left(store)
        assert provider.calls == []


async def test_a_notice_that_raced_the_delete_is_not_recorded(
    store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, _, _ = rig(store)
    # With a cached session, then without one.
    for cached in (True, False):
        if cached:
            await dispatcher._manager.get_or_create("cli:t", "cli")
        else:
            await dispatcher._manager.create("cli:t", "cli")
        hold = Hold()
        monkeypatch.setattr(store, "delete_session", hold.around(store.delete_session))
        deleting = asyncio.ensure_future(dispatcher._manager.delete("cli:t"))
        await hold.reached.wait()

        noting = asyncio.ensure_future(dispatcher.record_notice("cli", "cli:t", "n"))
        await asyncio.sleep(0)
        hold.go.set()

        assert await deleting and not await noting
        await nothing_left(store)
        monkeypatch.undo()


async def test_a_command_run_as_its_chat_is_deleted_makes_no_chat(
    store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, provider, adapter = rig(store)
    manager = dispatcher._manager
    await manager.create("cli:t", "cli")  # no session cached yet

    asking = asyncio.Event()

    async def run(sent: Message) -> str:
        asking.set()  # it waits for the delete's lock from here
        await manager.get_or_create(sent.thread_key, sent.channel)
        return "never said"

    dispatcher.set_commands(type("Commands", (), {"run": staticmethod(run)})())
    hold = Hold()
    monkeypatch.setattr(store, "delete_session", hold.around(store.delete_session))
    deleting = asyncio.ensure_future(manager.delete("cli:t"))
    await hold.reached.wait()
    ticket = Ticket()
    command = asyncio.ensure_future(
        dispatcher.handle(message("/context"), ticket=ticket)
    )
    await asking.wait()
    hold.go.set()

    assert await deleting
    await command
    await nothing_left(store)
    assert provider.calls == [] and adapter.sent == [] and ticket.ended


async def test_a_limit_set_as_its_chat_is_deleted_makes_no_chat(
    store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, _, _ = rig(store)
    hold = Hold()

    async def usage(session: Session) -> tuple[int, None]:
        return 0, None  # no limit is needed to clear one

    # Between the command getting the session and saving to it.
    monkeypatch.setattr(Session, "usage", hold.around(usage))

    with pytest.raises(ChatDeletedError):
        await delete_at(
            dispatcher,
            hold,
            set_chat_limit(dispatcher._manager, "cli:t", "cli", None),
        )

    await nothing_left(store)


async def test_a_chat_counts_as_removed_only_until_its_name_is_used_again(
    store: MessageStore,
) -> None:
    dispatcher, _, _ = rig(store)
    manager = dispatcher._manager
    assert not await manager.removed("cli:t")  # never there, so not removed
    await manager.create("cli:t", "cli")

    assert await manager.delete("cli:t")
    assert await manager.removed("cli:t")

    await manager.create("cli:t", "cli")
    assert not await manager.removed("cli:t")


async def test_a_flag_set_as_its_chat_is_deleted_is_ignored(
    store: MessageStore, monkeypatch: Any
) -> None:
    await store.ensure_session("cli:t", "cli")
    get = AsyncSession.get

    async def got_then_deleted(db: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        row = await get(db, *args, **kwargs)
        monkeypatch.undo()
        await store.delete_session("cli:t")
        return row

    # A write that reads the row first loses it right there.
    monkeypatch.setattr(AsyncSession, "get", got_then_deleted)
    await store.mark_owner_typed("cli:t")
    monkeypatch.setattr(AsyncSession, "get", got_then_deleted)
    await store.mark_turn_ended("cli:t", datetime.now(UTC))


async def test_a_schedule_firing_as_its_chat_is_deleted_makes_no_chat(
    engine: AsyncEngine, store: MessageStore, monkeypatch: Any
) -> None:
    dispatcher, provider, _ = rig(store)
    await dispatcher._manager.get_or_create("cli:t", "cli")
    factory = make_session_factory(engine)
    async with factory() as db:
        schedule = ScheduleRow(
            description="d",
            spec="@every 60",
            wake_channel="cli",
            wake_thread="cli:t",
            prompt="p",
        )
        db.add(schedule)
        await db.commit()
    firing = Firing(factory, dispatcher.handle, None, None, None)
    hold = Hold()
    monkeypatch.setattr(firing, "_reread", hold.around(firing._reread))

    await delete_at(dispatcher, hold, firing.run(schedule, lambda: True))

    await nothing_left(store)
    assert provider.calls == []
