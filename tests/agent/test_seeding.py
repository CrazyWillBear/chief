"""Creating a session with its model and effort in one step."""

import pytest

from chief.agent.manager import SessionManager
from chief.agent.seeding import create_made, create_seeded
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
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


def write_maker(text: str) -> None:
    session_dir("web:maker").mkdir(parents=True, exist_ok=True)
    (session_dir("web:maker") / SETTINGS_FILE).write_text(text)


async def test_a_made_session_whose_limits_cannot_be_saved_is_not_made(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_maker("ask:\n  - web_fetch\n")

    def refuse(thread_key: str, limits: dict[str, object]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manager.files, "set_limits", refuse)
    with pytest.raises(OSError):
        await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert await manager.channel("web:a") is None
    assert not session_dir("web:a").exists()


async def test_a_made_session_whose_row_cannot_be_created_leaves_no_folder(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_maker("ask:\n  - web_fetch\n")

    async def refuse(*args: object, **kwargs: object) -> bool:
        raise OSError("database locked")

    monkeypatch.setattr(manager, "create", refuse)
    with pytest.raises(OSError):
        await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert not session_dir("web:a").exists()


async def test_a_made_session_never_writes_into_an_existing_session(
    manager: SessionManager,
) -> None:
    write_maker("ask:\n  - web_fetch\n")
    await manager.set_model("web:a", "web", "opus")
    assert not await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert disk_settings("web:a") == {"model": "opus"}


@pytest.mark.parametrize(
    ("maker", "cut_off", "made"),
    [
        ("", False, {}),
        ("permissions: {chats: own}", False, {"permissions": {"chats": "own"}}),
        ("permissions: {chats: all, internet: yes}", False, {}),
        (
            "permissions: {chats: all, internet: no}",
            False,
            {"permissions": {"internet": "no"}},
        ),
        ("", True, {"permissions": {"chats": "own", "internet": "ask"}}),
        ("permissions: {chats: all}", True, {"permissions": {"internet": "ask"}}),
    ],
)
async def test_a_made_session_reads_no_more_chats_than_its_maker(
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    maker: str,
    cut_off: bool,
    made: dict[str, object],
) -> None:
    write_maker(maker)
    monkeypatch.setattr(manager.squads, "cut_off", lambda thread: cut_off)
    assert await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert disk_settings("web:a") == made


async def test_a_chat_with_other_people_never_gets_the_makers_wide_scope(
    store: MessageStore,
) -> None:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        audience=lambda channel, thread: channel == "web",
    )
    await store.ensure_session("web:maker", "web")
    write_maker("tools: {set: full}\npermissions: {chats: all}")
    assert await create_made(
        manager, ALIASES, "+15550000001", "imessage", "web:maker", None
    )
    assert disk_settings("+15550000001") == {"tools": {"set": ["texting"]}}
