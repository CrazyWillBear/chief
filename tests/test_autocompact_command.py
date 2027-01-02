"""``/autocompact``: one chat's compaction limit, or the default for all."""

from pathlib import Path

import pytest

from chief.adapters.base import OWNER, Message
from chief.agent.compaction import DEFAULT_RATIO, Compactor
from chief.agent.manager import SessionManager
from chief.agent.windows import WindowResolver
from chief.autocompact_command import (
    USAGE,
    AutocompactCommand,
    limit_text,
    lower_default_limit,
    parse_limit,
)
from chief.config import load_config
from chief.model_settings import apply_profiles
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from chief.tools import ToolRegistry
from tests.agent.test_compaction import chat
from tests.fakes import FakeProvider, set_default_autocompact


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run from a fresh folder: the default is saved to ./config.yaml."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def manager_for(
    store: MessageStore,
    home: Path,
    *,
    window: int | None = 10_000_000,
    ratio: float = DEFAULT_RATIO,
    windows: dict[str, int] | None = None,
    provider: FakeProvider | None = None,
    tools: ToolRegistry | None = None,
) -> SessionManager:
    provider = provider or FakeProvider([])
    compactor = None
    if window is not None:
        resolver = WindowResolver(
            windows={"m": window, **(windows or {})},
            default_window=window,
            aliases=[],
            base_url="",
            api_key="",
        )
        compactor = Compactor(provider, "m", resolver, ratio=ratio, keep_recent=4)
    return SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: tools or ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
        compactor=compactor,
        files=SessionFiles(home / "sessions"),
    )


async def say(
    manager: SessionManager, args: str, *, thread: str = "web:a", sender: str = OWNER
) -> str:
    message = Message(channel="web", sender=sender, thread_key=thread, text="/x")
    return await AutocompactCommand(manager).handle(args, message)


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("100", 100_000),
        ("100000", 100_000),
        ("100k", 100_000),
        (" 100K ", 100_000),
        ("1m", 1_000_000),
        ("10000", 10_000),
        ("0", 0),
    ],
)
def test_parse_limit_reads_plain_k_and_m_amounts(text: str, tokens: int) -> None:
    assert parse_limit(text) == tokens


@pytest.mark.parametrize("setting", [100_000, 123_456, 0.4, 0.125, 1.0])
def test_a_limit_text_reads_back_the_same(setting: int | float) -> None:
    assert parse_limit(limit_text(setting)) == setting


@pytest.mark.parametrize(
    ("text", "share"),
    [
        ("40%", 0.4),
        ("0.4", 0.4),
        (".4", 0.4),
        ("0.4%", 0.004),
        ("12.5%", 0.125),
        ("100%", 1.0),
    ],
)
def test_parse_limit_reads_a_percent_or_a_decimal_as_a_share(
    text: str, share: float
) -> None:
    limit = parse_limit(text)
    assert (limit, type(limit)) == (share, float)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "banana",
        "1.5m",
        "100kk",
        "-5",
        "0%",
        "0.0",
        "-40%",
        "-0.4",
        "101%",
        "1.0",
        "1.5",
        "%",
        "40%%",
        "40%k",
        "9" * 400 + "%",
    ],
)
def test_parse_limit_rejects_anything_else(text: str) -> None:
    assert parse_limit(text) is None


@pytest.mark.parametrize(
    ("text", "shown"), [("100", "100k"), ("100000", "100k"), ("100k", "100k")]
)
async def test_a_chat_limit_is_stored_and_confirmed(
    store: MessageStore, home: Path, text: str, shown: str
) -> None:
    manager = manager_for(store, home)
    reply = await say(manager, text)
    assert reply == f"This chat is now shortened at {shown} tokens."
    assert manager.files.autocompact("web:a") == 100_000


@pytest.mark.parametrize("text", ["40%", "0.4"])
async def test_a_chat_share_is_stored_as_a_share_and_shown_with_its_tokens(
    store: MessageStore, home: Path, text: str
) -> None:
    manager = manager_for(store, home, window=1_000_000)

    reply = await say(manager, text)

    assert reply == "This chat is now shortened at 40% of the window, 400k tokens."
    assert manager.files.autocompact("web:a") == 0.4
    assert (await say(manager, "")).startswith(
        "Compacts at 40% of the window, 400k tokens, set for this chat."
    )


async def test_a_chat_share_follows_the_chat_to_a_model_with_another_window(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=1_000_000, windows={"small": 200_000})
    await say(manager, "40%")

    await manager.set_model("web:a", "web", "small")

    assert (await say(manager, "")).startswith(
        "Compacts at 40% of the window, 80k tokens, set for this chat."
    )


async def test_a_default_share_of_40_percent_really_applies(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=1_000_000)
    await manager.get_or_create("web:a", "web")

    reply = await say(manager, "default 40%")

    assert reply == (
        "Default limit is now 40% of the window, 400k tokens. "
        "0 of 1 chats keep their own."
    )
    assert load_config(home / "config.yaml").compaction_limit == 0.4
    assert (await say(manager, "")).startswith(
        "Compacts at 40% of the window, 400k tokens, the default."
    )


@pytest.mark.parametrize(
    ("text", "saved", "shown"),
    [
        ("99%", 0.95, "95% of the window, 190k tokens"),
        ("195k", 190_000, "190k tokens"),
    ],
)
async def test_a_limit_above_95_percent_is_stored_as_95_with_a_warning(
    store: MessageStore, home: Path, text: str, saved: float, shown: str
) -> None:
    warning = " m holds 200k, so this was lowered to 190k."
    manager = manager_for(store, home, window=200_000)

    assert await say(manager, text) == f"This chat is now shortened at {shown}." + (
        warning
    )
    assert manager.files.autocompact("web:a") == saved

    assert await say(manager, f"default {text}") == (
        f"Default limit is now {shown}. 1 of 1 chats keep their own." + warning
    )
    assert load_config(home / "config.yaml").compaction_limit == saved


async def test_an_assumed_window_lowers_nothing_and_is_not_said_as_fact(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=200_000)
    await manager.set_model("web:a", "web", "guess")
    assumed = " 195k is above 95% of the window chief assumes, so 190k is used."

    assert await say(manager, "195k") == (
        "This chat is now shortened at 195k tokens." + assumed
    )
    assert manager.files.autocompact("web:a") == 195_000
    manager.change_default_profile(model="guess")
    assert await say(manager, "default 195k") == (
        "Default limit is now 195k tokens. 1 of 1 chats keep their own." + assumed
    )
    assert await lower_default_limit(manager) == ""
    assert load_config(home / "config.yaml").compaction_limit == 195_000


async def test_lowering_does_not_land_on_a_default_chosen_meanwhile(
    store: MessageStore, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / "config.yaml").write_text(
        "model_profiles:\n"
        "  Everyday: {model: m, autocompact: 500000}\n"
        "  Deep: {model: big, autocompact: 500000}\n"
        "default_profile: Everyday\n"
    )
    manager = manager_for(store, home, window=200_000)
    apply_profiles(manager, home / "config.yaml")
    compactor = manager.compactor
    assert compactor
    knows = compactor.knows_window

    async def chosen_meanwhile(model: str) -> bool:
        manager.make_default_profile("Deep")
        return await knows(model)

    monkeypatch.setattr(compactor, "knows_window", chosen_meanwhile)

    assert await lower_default_limit(manager) == ""
    config = load_config(home / "config.yaml")
    assert config.default_profile == "Deep"
    assert config.model_profiles["Deep"].autocompact == 500_000


@pytest.mark.parametrize(
    ("text", "saved", "window"),
    [
        ("95%", 0.95, 200_000),
        ("190k", 190_000, 200_000),
        ("95%", 0.95, 262_144),  # where 95% is no whole number of tokens
    ],
)
async def test_a_limit_at_95_percent_is_kept_as_set(
    store: MessageStore, home: Path, text: str, saved: float, window: int
) -> None:
    manager = manager_for(store, home, window=window)

    for args in (text, f"default {text}"):
        reply = await say(manager, args)
        assert "lowered" not in reply and "is above" not in reply
    assert manager.files.autocompact("web:a") == saved
    assert load_config(home / "config.yaml").compaction_limit == saved


async def test_the_default_is_held_to_the_default_models_window(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=1_000_000, windows={"small": 100_000})
    await manager.set_model("web:a", "web", "small")

    reply = await say(manager, "default 500k")

    assert "lowered" not in reply
    assert load_config(home / "config.yaml").compaction_limit == 500_000
    # This chat's smaller model is still held when the limit is used.
    assert reply.endswith(" 500k is above 95% of the window, so 95k is used.")


async def test_a_stored_limit_is_checked_again_against_the_window_in_use(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, windows={"small": 100_000})
    await say(manager, "500k")
    await manager.set_model("web:a", "web", "small")

    assert (await say(manager, "")).endswith(
        " 500k is above 95% of the window, so 95k is used."
    )


@pytest.mark.parametrize("text", ["1%", "default 1%"])
async def test_a_share_below_the_smallest_that_works_is_refused(
    store: MessageStore, home: Path, text: str
) -> None:
    manager = manager_for(store, home, window=100_000)

    assert await say(manager, text) == (
        "error: the smallest limit that works for this chat is 8k; nothing changed."
    )
    assert manager.files.autocompact("web:a") is None
    assert not (home / "config.yaml").exists()


async def test_a_limit_below_the_smallest_that_works_is_refused(
    store: MessageStore, home: Path
) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", chat(200))
    manager = manager_for(store, home)
    session = await manager.get_or_create("web:a", "web")
    measured = await session.usage()
    assert measured is not None
    _, limit = measured

    reply = await say(manager, "1k")

    assert reply == (
        "error: the smallest limit that works for this chat is "
        f"{limit.floor // 1000}k; nothing changed."
    )
    assert manager.files.autocompact("web:a") is None


@pytest.mark.parametrize("text", ["0", "default 0"])
async def test_zero_is_refused_naming_the_smallest_that_works(
    store: MessageStore, home: Path, text: str
) -> None:
    manager = manager_for(store, home)
    session = await manager.get_or_create("web:a", "web")
    measured = await session.usage()
    assert measured is not None

    assert await say(manager, text) == (
        "error: the smallest limit that works for this chat is "
        f"{measured[1].floor // 1000}k; nothing changed."
    )
    assert manager.files.autocompact("web:a") is None
    assert not (home / "config.yaml").exists()


@pytest.mark.parametrize(
    ("window", "ending"),
    [
        (10_000_000, "need at least {floor}."),
        # A floor above the cap: the cap still decides, so both are said.
        (
            5000,
            "need at least {floor}. "
            "{floor} is above 95% of the window, so 4,750 is used.",
        ),
    ],
)
async def test_a_default_too_small_for_this_chat_is_raised_and_says_why(
    store: MessageStore, home: Path, window: int, ending: str
) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", chat(200))
    manager = manager_for(store, home, window=window)
    set_default_autocompact(manager, 1000)
    session = await manager.get_or_create("web:a", "web")
    measured = await session.usage()
    assert measured is not None
    why = (
        " 1k is too small: this chat's instructions, tools and kept messages "
        + ending.format(floor=f"{measured[1].floor // 1000}k")
    )

    assert (await say(manager, "")).endswith(why)
    assert await say(manager, "default") == "This chat now follows the default." + why


async def test_bare_autocompact_shows_the_limit_its_source_and_the_amount_used(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home)
    assert (await say(manager, "")).startswith(
        "Compacts at 300k tokens, the default. This chat is at 0."
    )

    await say(manager, "100k")
    reply = await say(manager, "")

    assert reply.startswith("Compacts at 100k tokens, set for this chat.")
    session = await manager.get_or_create("web:a", "web")
    assert "/ 100k tokens before compaction" in await session.context()


async def test_default_with_no_number_removes_the_chats_own_limit(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home)
    await say(manager, "100k")

    reply = await say(manager, "default")

    assert reply == "This chat now follows the default."
    assert manager.files.autocompact("web:a") is None


async def test_default_with_a_number_saves_it_and_counts_chats_with_their_own(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home)
    await say(manager, "100k", thread="web:a")
    await manager.get_or_create("web:b", "web")

    reply = await say(manager, "default 200", thread="web:b")

    assert reply == "Default limit is now 200k tokens. 1 of 2 chats keep their own."
    assert load_config(home / "config.yaml").compaction_limit == 200_000
    assert manager.files.autocompact("web:a") == 100_000
    session = await manager.get_or_create("web:b", "web")
    assert "200k tokens before compaction" in await session.context()


async def test_a_default_reply_never_names_this_chats_own_limit(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=10_000_000)
    await say(manager, "9m")

    reply = await say(manager, "default 200")

    assert reply == "Default limit is now 200k tokens. 1 of 1 chats keep their own."


async def test_default_clear_says_the_built_in_default_is_capped_on_a_small_window(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=200_000)

    reply = await say(manager, "default clear")

    assert "300k is above 95% of the window, so 190k is used." in reply


async def test_default_clear_notes_the_cap_like_a_number_when_this_chat_has_its_own(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=200_000)
    await say(manager, "50k")
    note = "300k is above 95% of the window, so 190k is used."

    assert (await say(manager, "default 300k")).endswith(
        "m holds 200k, so this was lowered to 190k."
    )
    assert (await say(manager, "default clear")).endswith(note)


@pytest.mark.parametrize("own", [False, True])
async def test_default_clear_says_when_the_ratio_decides_from_then_on(
    store: MessageStore, home: Path, own: bool
) -> None:
    (home / "config.yaml").write_text("compaction:\n  ratio: 0.5\n")
    manager = manager_for(store, home, window=200_000, ratio=0.5)
    if own:
        await say(manager, "50k")
    else:
        await manager.get_or_create("web:a", "web")

    reply = await say(manager, "default clear")

    assert reply == (
        "Default limit now comes from compaction.ratio: 100k tokens for this "
        f"chat's window. {int(own)} of 1 chats keep their own."
    )


async def test_default_clear_reports_the_running_ratio_not_one_edited_after_boot(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=200_000, ratio=0.5)
    await say(manager, "50k")
    (home / "config.yaml").write_text("compaction:\n  ratio: 0.9\n")

    reply = await say(manager, "default clear")

    assert "compaction.ratio: 100k tokens" in reply
    await say(manager, "default")
    assert (await say(manager, "")).startswith("Compacts at 100k tokens")


@pytest.mark.parametrize("own", [False, True])
async def test_a_ratio_of_exactly_0_40_counts_as_not_chosen(
    store: MessageStore, home: Path, own: bool
) -> None:
    (home / "config.yaml").write_text("compaction:\n  ratio: 0.40\n")
    ratio = load_config(home / "config.yaml").compaction_ratio
    manager = manager_for(store, home, ratio=ratio)
    if own:
        await say(manager, "50k")
    else:
        await manager.get_or_create("web:a", "web")

    reply = await say(manager, "default clear")

    assert reply == (
        "Default limit is now the built-in 300k tokens. "
        f"{int(own)} of 1 chats keep their own."
    )


async def test_default_clear_sets_the_default_back_to_the_built_in(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home)
    await say(manager, "default 200")

    await say(manager, "default clear")

    assert load_config(home / "config.yaml").compaction_limit == 0
    session = await manager.get_or_create("web:a", "web")
    assert "300k tokens before compaction" in await session.context()


@pytest.mark.parametrize("text", ["100k", "default", "default 200", "default clear"])
async def test_a_non_owner_changes_nothing(
    store: MessageStore, home: Path, text: str
) -> None:
    manager = manager_for(store, home)

    reply = await say(manager, text, sender="someone")

    assert reply == "error: only the owner can change the compaction limit."
    assert manager.files.autocompact("web:a") is None
    assert not (home / "config.yaml").exists()
    session = await manager.get_or_create("web:a", "web")
    assert "300k tokens before compaction" in await session.context()


@pytest.mark.parametrize(
    "text",
    [
        "banana",
        "1.5m",
        "0%",
        "-40%",
        "101%",
        "default banana",
        "default 0%",
        "default 101%",
    ],
)
async def test_a_bad_amount_gets_the_usage_line_and_changes_nothing(
    store: MessageStore, home: Path, text: str
) -> None:
    manager = manager_for(store, home)
    assert await say(manager, text) == USAGE
    assert manager.files.autocompact("web:a") is None
    assert not (home / "config.yaml").exists()


async def test_without_compaction_the_command_says_so(
    store: MessageStore, home: Path
) -> None:
    manager = manager_for(store, home, window=None)
    assert await say(manager, "") == "compaction is not configured"
    assert await say(manager, "100k") == "compaction is not configured"


async def test_a_chat_limit_that_cannot_be_saved_says_so(
    store: MessageStore, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = manager_for(store, home)

    def refuse(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manager.files, "set", refuse)

    reply = await say(manager, "100k")

    assert reply == "could not save this chat's setting, nothing changed: disk full"


async def test_a_default_that_cannot_be_saved_changes_nothing(
    store: MessageStore, home: Path
) -> None:
    (home / "config.yaml").write_text("budget:\n  cap_usd: -1\n")  # invalid
    manager = manager_for(store, home)

    reply = await say(manager, "default 200")

    assert reply.startswith("could not save to config.yaml, nothing changed:")
    session = await manager.get_or_create("web:a", "web")
    assert "300k tokens before compaction" in await session.context()


async def test_a_too_small_default_is_refused_and_nothing_is_written(
    store: MessageStore, home: Path
) -> None:
    await store.ensure_session("web:a", "web")
    await store.append("web:a", chat(200))
    manager = manager_for(store, home)
    session = await manager.get_or_create("web:a", "web")
    measured = await session.usage()
    assert measured is not None
    _, limit = measured

    reply = await say(manager, "default 1k")

    assert reply.startswith(
        f"error: the smallest limit that works for this chat is {limit.floor // 1000}k"
    )
    assert not (home / "config.yaml").exists()
