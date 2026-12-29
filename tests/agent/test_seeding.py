"""Creating a session with its model and effort in one step."""

import pytest

from chief.agent.manager import SessionManager
from chief.agent.seeding import create_seeded
from chief.persistence.store import MessageStore
from chief.provider.model_names import UnknownModelError
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, disk_settings

ALIASES = frozenset({"opus"})


@pytest.fixture
def manager(store: MessageStore) -> SessionManager:
    return SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
    )


async def test_a_new_session_gets_its_model_and_effort(manager: SessionManager) -> None:
    assert await create_seeded(
        manager, ALIASES, "web:a", "web", model="opus", effort="high"
    )
    assert disk_settings("web:a") == {"model": "opus", "effort": "high"}


async def test_default_effort_stores_nothing(manager: SessionManager) -> None:
    assert await create_seeded(manager, ALIASES, "web:a", "web", effort="default")
    assert disk_settings("web:a") == {}


async def test_an_unknown_model_leaves_no_session(manager: SessionManager) -> None:
    with pytest.raises(UnknownModelError):
        await create_seeded(manager, ALIASES, "web:a", "web", model="sonet")
    assert await manager.channel("web:a") is None


async def test_an_existing_session_is_left_alone(manager: SessionManager) -> None:
    await manager.set_model("web:a", "web", "opus")
    assert not await create_seeded(manager, ALIASES, "web:a", "web", model="v/other")
    assert disk_settings("web:a") == {"model": "opus"}


async def test_new_tells_open_pages_after_the_model_is_set(
    manager: SessionManager,
) -> None:
    seen: list[dict[str, object]] = []
    manager.set_on_listing(lambda: seen.append(disk_settings("web:a")))
    await create_seeded(manager, ALIASES, "web:a", "web", model="opus", effort="high")
    await create_seeded(manager, ALIASES, "web:a", "web")  # not new: tells nobody
    assert seen == [{"model": "opus", "effort": "high"}]
