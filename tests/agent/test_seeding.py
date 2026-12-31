"""Creating a session with its model and effort in one step."""

from contextlib import nullcontext

import pytest

from chief.agent.manager import SessionManager
from chief.agent.seeding import create_made, create_seeded
from chief.agent.tool_sets import ToolSets
from chief.config.schema import ToolProfile
from chief.permissions import Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles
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
        ("", True, {"permissions": {"chats": "own"}}),
        ("permissions: {chats: all}", True, {}),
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


@pytest.mark.parametrize(
    ("maker", "cut_off", "held"),
    [
        ("", False, {"internet": "ask"}),
        ("", True, {"chats": "own", "internet": "ask"}),
        ("tools: {set: basic}", False, {"chats": "own", "internet": "ask"}),
        ("tools: {set: online}", False, {"chats": "own"}),
        ("permissions: {internet: no}", False, {"internet": "no"}),
        ("permissions: {internet: yes, chats: own}", False, {"chats": "own"}),
        ("permissions: {internet: yes, chats: all}", False, {}),
    ],
)
async def test_a_group_never_gives_a_made_chat_more_than_its_maker_has(
    store: MessageStore,
    monkeypatch: pytest.MonkeyPatch,
    maker: str,
    cut_off: bool,
    held: dict[str, str],
) -> None:
    """The owner gave ``texting`` both, for the chats the owner makes there."""
    files = SessionFiles()
    wide = Permissions("all", "yes")
    groups = {
        "texting": ToolProfile(allow=("send_msg",), permissions=wide),
        "online": ToolProfile(permissions=Permissions(internet="yes")),
    }
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        files=files,
        tool_sets=ToolSets(files, groups),
        audience=lambda channel, thread: channel == "web",
    )
    monkeypatch.setattr(manager.squads, "cut_off", lambda thread: cut_off)
    await store.ensure_session("web:maker", "web")
    write_maker(maker)
    made = (manager, ALIASES, "+15550000001", "imessage", "web:maker", None)
    assert await create_made(*made)
    assert disk_settings("+15550000001").get("permissions", {}) == held


@pytest.mark.parametrize(
    ("maker", "cut_off", "groups", "held"),
    [
        # ``full`` passes on any group, but not the internet it asks for itself.
        ("tools: {set: full}", False, ["basic", "online"], {"internet": "ask"}),
        ("", True, ["reader"], {"chats": "own"}),
        ("permissions: {internet: no}", False, ["basic"], {"internet": "no"}),
        ("tools: {set: [basic, online]}", False, ["basic", "online"], {}),
        ("tools: {set: [basic, online]}", False, ["basic"], {}),
        ("permissions: {internet: yes}", False, ["online"], {}),
        ("permissions: {files: own}", False, ["everywhere"], {"files": "own"}),
        (None, False, ["online", "reader"], {}),
    ],
)
async def test_a_squads_groups_never_give_more_than_the_maker_may_reach(
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    maker: str | None,
    cut_off: bool,
    groups: list[str],
    held: dict[str, str],
) -> None:
    manager.tool_sets.set_profiles(
        {
            "online": ToolProfile(permissions=Permissions(internet="yes")),
            "reader": ToolProfile(permissions=Permissions(chats="all")),
            "everywhere": ToolProfile(permissions=Permissions(files="any")),
        }
    )
    monkeypatch.setattr(manager.squads, "cut_off", lambda thread: cut_off)
    if maker is not None:
        write_maker(maker)
    by = None if maker is None else "web:maker"
    assert await create_made(manager, ALIASES, "web:a", "web", by, None, groups=groups)
    made = disk_settings("web:a")
    assert made["tools"] == {"set": groups}
    assert made.get("permissions", {}) == held


async def test_a_made_session_without_a_maker_gets_the_groups(
    manager: SessionManager,
) -> None:
    groups = ["basic", "file-ops"]
    assert await create_made(
        manager, ALIASES, "web:a", "web", None, None, groups=groups
    )
    assert disk_settings("web:a") == {"tools": {"set": ["basic", "file-ops"]}}


async def test_a_made_session_with_no_tools_block_gets_all_the_groups(
    manager: SessionManager,
) -> None:
    write_maker("ask:\n  - web_fetch\n")
    assert await create_made(
        manager,
        ALIASES,
        "web:a",
        "web",
        "web:maker",
        None,
        groups=["basic", "file-ops"],
    )
    assert disk_settings("web:a") == {
        "ask": ["web_fetch"],
        "tools": {"set": ["basic", "file-ops"]},
    }


async def test_a_made_session_gets_only_the_groups_its_maker_has(
    manager: SessionManager,
) -> None:
    write_maker(
        "ask:\n  - web_fetch\n"
        "tools:\n  set: [basic]\n  on: [shell]\n  off: {web_fetch: owner}\n"
    )
    assert await create_made(
        manager,
        ALIASES,
        "web:a",
        "web",
        "web:maker",
        None,
        groups=["basic", "developer"],
    )
    assert disk_settings("web:a") == {
        "ask": ["web_fetch"],
        "tools": {"set": ["basic"], "off": {"web_fetch": "owner"}},
    }


async def test_a_maker_offered_everything_passes_on_all_the_groups(
    manager: SessionManager,
) -> None:
    write_maker("tools:\n  set: full\n  off: {shell: owner}\n")
    assert await create_made(
        manager,
        ALIASES,
        "web:a",
        "web",
        "web:maker",
        None,
        groups=["basic", "developer"],
    )
    assert disk_settings("web:a") == {
        "tools": {"set": ["basic", "developer"], "off": {"shell": "owner"}}
    }


@pytest.mark.parametrize(
    ("maker", "kept"),
    [
        ("tools: {set: basic}", ["basic"]),
        ("tools: {set: [basic, reader]}", ["basic", "reader"]),
        ("tools: {set: full}", ["basic", "reader"]),
    ],
)
async def test_a_group_that_reads_all_chats_is_passed_on_only_by_who_has_it(
    manager: SessionManager, maker: str, kept: list[str]
) -> None:
    write_maker(maker)
    groups = ["basic", "reader"]
    reader = ToolProfile(allow=("read_file",), permissions=Permissions(chats="all"))
    manager.tool_sets.set_profiles({"reader": reader})
    await create_made(
        manager, ALIASES, "web:a", "web", "web:maker", None, groups=groups
    )
    sets = ToolSets(manager.files, {"reader": reader})
    assert sets.chosen("web:a", other_people=False) == kept
    reads = sets.permissions("web:a", other_people=False).chats
    assert (reads == "all") == ("reader" in kept)


async def test_a_maker_held_to_its_own_chat_passes_that_on_with_the_groups(
    manager: SessionManager,
) -> None:
    write_maker("permissions: {chats: own}")
    await create_made(
        manager, ALIASES, "web:a", "web", "web:maker", None, groups=["full"]
    )
    sets = ToolSets(manager.files)
    assert sets.permissions("web:a", other_people=False).chats == "own"


async def test_a_maker_with_none_of_the_groups_makes_nothing(
    manager: SessionManager,
) -> None:
    write_maker("tools:\n  set: basic\n")
    with pytest.raises(PermissionError, match="none of the squad's starting"):
        await create_made(
            manager, ALIASES, "web:a", "web", "web:maker", None, groups=["file-ops"]
        )
    assert await manager.channel("web:a") is None
    assert not session_dir("web:a").exists()


@pytest.mark.parametrize(
    ("maker", "tools"),
    [
        (
            "tools: {set: [basic], on: [shell], off: {web_fetch: owner}}",
            {"set": ["basic"], "off": {"web_fetch": "owner"}},
        ),
        ("tools: {set: gone, on: [shell]}", {"set": ["gone"]}),  # never every tool
    ],
)
async def test_a_maker_with_none_of_the_default_groups_passes_on_its_own(
    manager: SessionManager, maker: str, tools: dict[str, object]
) -> None:
    write_maker(maker)
    assert await create_made(
        manager,
        ALIASES,
        "web:a",
        "web",
        "web:maker",
        None,
        groups=["developer"],
        or_makers=True,
    )
    assert disk_settings("web:a") == {"tools": tools}


async def test_a_maker_with_a_bad_tools_block_makes_nothing(
    manager: SessionManager,
) -> None:
    write_maker("tools:\n  set: []\n")
    with pytest.raises(OSError):
        await create_made(
            manager, ALIASES, "web:a", "web", "web:maker", None, groups=["basic"]
        )
    assert await manager.channel("web:a") is None
    assert not session_dir("web:a").exists()


@pytest.mark.parametrize(
    ("asked", "made"),
    [("web:maker", {}), ("web:a", {"tools": {"set": ["basic"]}})],
)
async def test_a_maker_whose_tools_turn_bad_meanwhile_passes_on_no_more(
    manager: SessionManager,
    monkeypatch: pytest.MonkeyPatch,
    asked: str,
    made: dict[str, object],
) -> None:
    write_maker("tools: {set: basic}")
    channel = manager.channel

    async def then_bad(thread_key: str) -> str | None:
        if thread_key == asked:
            write_maker("tools: {set: []}")
        return await channel(thread_key)

    monkeypatch.setattr(manager, "channel", then_bad)
    groups = ["basic", "developer"]
    # Bad before its groups are read, it makes nothing; after, they count as read.
    with nullcontext() if made else pytest.raises(OSError, match="not copied"):
        await create_made(
            manager, ALIASES, "web:a", "web", "web:maker", None, groups=groups
        )
    assert disk_settings("web:a") == made


async def test_groups_leave_an_existing_session_alone(
    manager: SessionManager,
) -> None:
    write_maker("tools:\n  set: [basic]\n")
    await manager.set_model("web:a", "web", "opus")
    assert not await create_made(
        manager, ALIASES, "web:a", "web", "web:maker", None, groups=["basic"]
    )
    assert disk_settings("web:a") == {"model": "opus"}


async def test_without_a_maker_a_failing_limit_save_makes_nothing(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(thread_key: str, limits: dict[str, object]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manager.files, "set_limits", refuse)
    with pytest.raises(OSError):
        await create_made(
            manager, ALIASES, "web:a", "web", None, None, groups=["basic"]
        )
    assert await manager.channel("web:a") is None
    assert not session_dir("web:a").exists()


async def test_a_session_made_from_groups_alone_has_no_maker_to_record(
    manager: SessionManager,
) -> None:
    told: list[tuple[str, str]] = []

    async def on_made(thread_key: str, maker: str) -> None:
        told.append((thread_key, maker))

    assert await create_made(
        manager, ALIASES, "web:a", "web", None, on_made, groups=["basic"]
    )
    assert told == []


LEFT_OUT = {
    "full": ToolProfile(("*",), ("server:mail",), Permissions(chats="all")),
    "mail": ToolProfile(("server:mail",)),
}


@pytest.mark.parametrize(
    ("block", "copied"),
    [
        ("{set: [full, mail]}", {"set": ["full"]}),
        ("{set: [mail, full], on: [mcp_mail_send]}", {"set": ["full"]}),
        (
            "{set: full, on: [x], off: {y: owner}}",
            {"set": ["full"], "off": {"y": "owner"}},
        ),
        ("{on: [mcp_mail_send]}", None),
        ("{set: [basic, mail], on: [x]}", {"set": ["basic", "mail"], "on": ["x"]}),
    ],
)
async def test_what_a_chat_on_full_has_besides_stays_with_it(
    manager: SessionManager, block: str, copied: dict[str, object] | None
) -> None:
    manager.tool_sets.set_profiles(LEFT_OUT)
    write_maker(f"tools: {block}\n")
    assert await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert disk_settings("web:a").get("tools") == copied


@pytest.mark.parametrize(
    ("maker", "kept"),
    [
        ("{set: full}", ["basic"]),
        ("{set: [full, mail]}", ["basic", "mail"]),  # it has the group itself
        ("{set: full, on: [mcp_mail_send]}", ["basic"]),
    ],
)
async def test_a_squad_gets_from_full_only_what_full_offers(
    manager: SessionManager, maker: str, kept: list[str]
) -> None:
    manager.tool_sets.set_profiles(LEFT_OUT)
    write_maker(f"tools: {maker}\n")
    groups = ["basic", "mail"]
    await create_made(
        manager, ALIASES, "web:a", "web", "web:maker", None, groups=groups
    )
    assert disk_settings("web:a")["tools"] == {"set": kept}


@pytest.mark.parametrize(
    ("maker", "default", "kept"),
    [
        # What it may pass on comes first, even if its own groups are more.
        ("{set: [basic, file-ops]}", ["basic", "mail"], ["basic"]),
        # Only with none of the default does it pass on its own.
        ("{set: [basic, file-ops], on: [shell]}", ["mail"], ["basic", "file-ops"]),
        # On ``full``, that is ``full`` alone, without what is on top of it.
        ("{set: [notes, full], on: [mcp_mail_send]}", ["mail"], ["full"]),
        ("{on: [mcp_mail_send]}", ["mail"], ["full"]),
        # A default its groups together offer all of counts as one it has.
        ("{set: [basic, file-ops, terminal]}", ["developer"], ["developer"]),
        ("{set: [basic, terminal]}", ["developer"], ["basic", "terminal"]),
        # Permissions alone do no work, so they neither count nor come on top.
        ("{set: basic}", ["developer", "online"], ["basic"]),
        ("{set: [basic, online]}", ["developer", "online"], ["basic", "online"]),
        ("{set: full}", ["mail", "online"], ["full"]),
        ("{set: [full, online]}", ["mail", "online"], ["full"]),
        # Unless the default is just that, and the maker has all of it.
        ("{set: [basic, online]}", ["online"], ["online"]),
        ("{set: basic}", ["online"], ["basic"]),
    ],
)
async def test_a_maker_passes_on_the_default_it_is_offered_or_else_its_own(
    manager: SessionManager, maker: str, default: list[str], kept: list[str]
) -> None:
    more = {
        "notes": ToolProfile(("read_file",)),
        "terminal": ToolProfile(("shell", "spawn_agent")),
        "online": ToolProfile(permissions=Permissions(internet="yes")),
    }
    manager.tool_sets.set_profiles({**LEFT_OUT, **more})
    write_maker(f"tools: {maker}\n")
    assert await create_made(
        manager,
        ALIASES,
        "web:a",
        "web",
        "web:maker",
        None,
        groups=default,
        or_makers=True,
    )
    assert disk_settings("web:a")["tools"] == {"set": kept}
