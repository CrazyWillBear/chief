"""Creating a session with its model and effort in one step."""

import asyncio
from contextlib import nullcontext

import pytest

from chief.agent.manager import IMESSAGE_TEMPLATE, SessionManager
from chief.agent.seeding import create_made, create_seeded
from chief.agent.tool_sets import ToolSets
from chief.config.schema import ToolProfile
from chief.home import code_dir
from chief.permissions import Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import INSTRUCTIONS_FILE, SessionFiles
from chief.persistence.store import MessageStore
from chief.provider.model_names import UnknownModelError
from chief.tools import ToolRegistry
from tests.fakes import FakeProvider, disk_settings, write_settings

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


def write_maker(text: str, maker: str = "web:maker") -> None:
    write_settings(maker, text)


LEFTOVER = (
    "allow: [shell]\n"
    "ask: [shell]\n"
    "auto: true\n"
    "autocompact: 1000\n"
    "effort: high\n"
    "mcp: {shown: ['mcp_mail_*'], hidden: ['fs_*']}\n"
    "model: opus\n"
    "permissions: {internet: yes}\n"
    "pinned: true\n"
    "tools: {set: full}\n"
)


def leave(thread_key: str, settings: str = LEFTOVER) -> None:
    """Leave both of a chat's files behind, as one that is gone can."""
    write_settings(thread_key, settings)
    (session_dir(thread_key) / INSTRUCTIONS_FILE).write_text("Old orders.\n")


def files_of(thread_key: str) -> dict[str, str]:
    return {path.name: path.read_text() for path in session_dir(thread_key).iterdir()}


@pytest.mark.parametrize("how", ["maker", "no_maker", "get_or_create"])
async def test_a_new_chat_keeps_nothing_from_a_leftover_folder(
    manager: SessionManager, how: str
) -> None:
    leave("web:a")
    if how == "get_or_create":
        await manager.get_or_create("web:a", "web")
    elif how == "maker":
        assert await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    else:
        assert await create_made(manager, ALIASES, "web:a", "web", None, None)
    assert files_of("web:a") == {INSTRUCTIONS_FILE: ""}
    assert manager.mcp.shown("web:a") == manager.mcp.hidden("web:a") == ()


async def test_a_new_imessage_chat_gets_the_template_over_leftover_instructions(
    manager: SessionManager,
) -> None:
    leave("+15550000000")
    assert await manager.create("+15550000000", "imessage")
    template = (code_dir() / IMESSAGE_TEMPLATE).read_text(encoding="utf-8")
    assert files_of("+15550000000") == {INSTRUCTIONS_FILE: template}


async def test_a_new_chat_is_not_blocked_by_a_leftover_file_that_cannot_be_used(
    manager: SessionManager,
) -> None:
    leave("web:a", "tools: [")
    assert manager.files.blocked("web:a") is not None
    assert await manager.create("web:a", "web")
    assert manager.files.blocked("web:a") is None
    assert manager.files.take_problem("web:a") is None


@pytest.mark.parametrize("groups", [(), ("texting",)], ids=["maker", "groups"])
async def test_the_limits_written_for_a_new_chat_survive_the_reset(
    manager: SessionManager, groups: tuple[str, ...]
) -> None:
    write_maker("ask: [web_fetch]\n")
    leave("web:a")
    maker = None if groups else "web:maker"
    assert await create_made(
        manager, ALIASES, "web:a", "web", maker, None, model="opus", groups=groups
    )
    wrote: dict[str, object] = (
        {"tools": {"set": ["texting"]}} if groups else {"ask": ["web_fetch"]}
    )
    assert disk_settings("web:a") == {**wrote, "model": "opus"}


async def test_making_a_chat_twice_at_once_keeps_the_limits_it_was_made_with(
    manager: SessionManager,
) -> None:
    made = await asyncio.gather(
        manager.create("web:a", "web", limits={"ask": ["shell"]}),
        manager.create("web:a", "web"),
    )
    assert list(made) == [True, False]
    assert disk_settings("web:a") == {"ask": ["shell"]}


async def test_an_existing_chat_keeps_its_files_loaded_or_not(
    manager: SessionManager,
) -> None:
    assert await manager.create("web:a", "web")
    leave("web:a")
    left = files_of("web:a")
    assert not await manager.create("web:a", "web")  # not loaded
    await manager.get_or_create("web:a", "web")
    assert not await manager.create("web:a", "web")  # loaded
    await manager.get_or_create("web:a", "web")
    assert not await create_made(manager, ALIASES, "web:a", "web", "web:maker", None)
    assert files_of("web:a") == left


async def test_a_new_chat_never_deletes_through_a_linked_folder(
    manager: SessionManager,
) -> None:
    leave("web:elsewhere")
    left = files_of("web:elsewhere")
    session_dir("web:a").symlink_to(session_dir("web:elsewhere").resolve())
    assert await manager.create("web:a", "web")
    assert files_of("web:elsewhere") == left
    assert manager.files.blocked("web:a") is not None


async def test_a_chat_whose_leftover_cannot_be_removed_is_not_made(
    manager: SessionManager,
) -> None:
    (session_dir("web:a") / INSTRUCTIONS_FILE).mkdir(parents=True)
    with pytest.raises(OSError):
        await manager.create("web:a", "web")
    assert await manager.channel("web:a") is None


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
    manager: SessionManager, store: MessageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_maker("ask:\n  - web_fetch\n")

    async def refuse(*args: object, **kwargs: object) -> bool:
        raise OSError("database locked")

    monkeypatch.setattr(store, "ensure_session", refuse)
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


@pytest.mark.parametrize(
    ("maker", "tools"),
    [
        ("tools: {set: full}\npermissions: {chats: all}", {"set": ["texting"]}),
        ("tools: {set: [], on: [shell]}", {"set": []}),
    ],
)
async def test_a_chat_with_other_people_gets_no_more_than_texting_or_its_maker(
    store: MessageStore, maker: str, tools: dict[str, object]
) -> None:
    manager = only_web_is_the_owners(store)
    await store.ensure_session("web:maker", "web")
    write_maker(maker)
    assert await create_made(
        manager, ALIASES, "+15550000001", "imessage", "web:maker", None
    )
    assert disk_settings("+15550000001") == {"tools": tools}


async def test_messaging_the_owners_chats_unasked_is_not_copied(
    store: MessageStore,
) -> None:
    manager = only_web_is_the_owners(store)
    maker, made = "+15550000001", "+15550000002"
    await store.ensure_session(maker, "imessage")
    write_maker("tools: {on: [send_msg, shell], unasked: [send_msg]}", maker)
    assert await create_made(manager, ALIASES, made, "imessage", maker, None)
    # ``on`` only offers it, as the maker has it.
    offered = {"set": ["texting"], "on": ["send_msg", "shell"]}
    assert disk_settings(made) == {"tools": offered}


def only_web_is_the_owners(store: MessageStore) -> SessionManager:
    return SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
        audience=lambda channel, thread: channel == "web",
    )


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
    ("maker", "groups", "kept"),
    [
        # Its own group, as the squad's covers it.
        ("{set: file-ops}", ["developer"], ["file-ops"]),
        ("{set: [basic, file-ops]}", ["full"], ["basic", "file-ops"]),
        # One it has and one the squad's covers, each once.
        ("{set: [developer, file-ops]}", ["developer"], ["developer", "file-ops"]),
        # Not one that reaches further than the squad's, or that gives nothing.
        ("{set: [file-ops, online]}", ["developer"], ["file-ops"]),
        ("{set: [file-ops, helpers]}", ["developer"], ["file-ops"]),
    ],
)
async def test_a_maker_passes_on_its_own_groups_as_far_as_the_squads_cover_them(
    manager: SessionManager, maker: str, groups: list[str], kept: list[str]
) -> None:
    manager.tool_sets.set_profiles(
        {
            "online": ToolProfile(permissions=Permissions(internet="yes")),
            "helpers": ToolProfile(deny=("shell",)),  # for subagents alone
        }
    )
    write_maker(f"tools: {maker}\n")
    await create_made(
        manager, ALIASES, "web:a", "web", "web:maker", None, groups=groups
    )
    assert disk_settings("web:a")["tools"] == {"set": kept}


async def test_a_maker_with_a_bad_tools_block_makes_nothing(
    manager: SessionManager,
) -> None:
    write_maker("tools:\n  set: ['']\n")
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
            write_maker("tools: {set: ['']}")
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
