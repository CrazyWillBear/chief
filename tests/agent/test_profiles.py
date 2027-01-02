"""Which model, effort and limit a chat runs on: its own, its profile, the default."""

from pathlib import Path

import pytest

from chief.agent.manager import SessionManager
from chief.config import ProfileSpec
from chief.persistence.store import MessageStore
from tests.fakes import FakeProvider, text_turn
from tests.test_autocompact_command import manager_for

PROFILES = {
    "Everyday": ProfileSpec("day/model", "low", 100_000),
    "Deep": ProfileSpec("deep/model", "high", 200_000),
    "Bare": ProfileSpec("bare/model"),
}


async def _drop(text: str) -> None:
    pass


def _manager(store: MessageStore, home: Path) -> tuple[SessionManager, FakeProvider]:
    provider = FakeProvider([text_turn("ok") for _ in range(6)])
    manager = manager_for(store, home, provider=provider)
    manager.set_profiles(PROFILES, "Everyday")
    return manager, provider


async def _turn(
    manager: SessionManager, provider: FakeProvider
) -> tuple[str, str | None, int]:
    """One turn: the model and effort sent, and the chat's compaction limit."""
    session = await manager.get_or_create("cli:t", "cli")
    await session.run_turn("hi", _drop, sender="owner")
    usage = await session.usage()
    assert usage is not None
    return provider.models[-1], provider.samplings[-1].effort, usage[1].asked or 0


async def test_a_picked_profile_decides_and_an_edit_of_it_follows(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    assert await _turn(manager, provider) == ("day/model", "low", 100_000)

    await manager.pick_profile("cli:t", "cli", "Deep")
    assert await _turn(manager, provider) == ("deep/model", "high", 200_000)

    edited = ProfileSpec("new/model", "max", 150_000)
    manager.set_profiles({**PROFILES, "Deep": edited}, "Everyday")
    assert await _turn(manager, provider) == ("new/model", "max", 150_000)


async def test_the_chats_own_values_win_until_a_profile_is_picked(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    await manager.pick_profile("cli:t", "cli", "Deep")
    await manager.set_model("cli:t", "cli", "own/model")
    await manager.set_effort("cli:t", "cli", "xhigh")
    await manager.set_autocompact("cli:t", "cli", 50_000)
    assert await _turn(manager, provider) == ("own/model", "xhigh", 50_000)
    assert manager.files.profile("cli:t") == "Deep"

    await manager.pick_profile("cli:t", "cli", "Everyday")

    assert await _turn(manager, provider) == ("day/model", "low", 100_000)


async def test_what_a_profile_leaves_out_comes_from_the_default_one(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    await manager.pick_profile("cli:t", "cli", "Bare")

    assert await _turn(manager, provider) == ("bare/model", "low", 100_000)


async def test_a_chat_with_no_profile_follows_whichever_is_default(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    await _turn(manager, provider)

    manager.set_profiles(PROFILES, "Deep")

    assert await _turn(manager, provider) == ("deep/model", "high", 200_000)


async def test_a_one_off_model_takes_medium_and_the_default_limit(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    await manager.set_model("cli:t", "cli", "own/model")

    assert await _turn(manager, provider) == ("own/model", None, 100_000)


async def test_a_chat_set_to_the_default_profiles_model_keeps_its_effort(
    store: MessageStore, tmp_path: Path
) -> None:
    # What a chat naming the default model ran on before there were profiles.
    manager, provider = _manager(store, tmp_path)
    await manager.set_model("cli:t", "cli", "day/model")

    assert await _turn(manager, provider) == ("day/model", "low", 100_000)


async def test_a_chat_whose_profile_is_gone_runs_on_the_default(
    store: MessageStore, tmp_path: Path
) -> None:
    manager, provider = _manager(store, tmp_path)
    await manager.pick_profile("cli:t", "cli", "Deep")

    manager.set_profiles({"Everyday": PROFILES["Everyday"]}, "Everyday")

    assert await _turn(manager, provider) == ("day/model", "low", 100_000)
    assert manager.files.profile("cli:t") == "Deep"


@pytest.mark.parametrize("cleared", [False, True])
async def test_the_profile_survives_a_resumed_session(
    store: MessageStore, tmp_path: Path, cleared: bool
) -> None:
    manager, provider = _manager(store, tmp_path)
    await manager.pick_profile("cli:t", "cli", "Deep")
    if cleared:
        await manager.clear("cli:t", actor="owner")
    else:
        manager, provider = _manager(store, tmp_path)

    assert (await _turn(manager, provider))[0] == "deep/model"


async def test_clearing_the_model_keeps_the_profile_and_the_chats_other_values(
    store: MessageStore, tmp_path: Path
) -> None:
    # What the "Default (model)" choice of the web does: it names the profile's model.
    manager, provider = _manager(store, tmp_path)
    await manager.pick_profile("cli:t", "cli", "Deep")
    await manager.set_model("cli:t", "cli", "own/model")
    await manager.set_effort("cli:t", "cli", "xhigh")
    await manager.set_autocompact("cli:t", "cli", 50_000)

    await manager.clear_model("cli:t", "cli")

    assert manager.files.profile("cli:t") == "Deep"
    assert await _turn(manager, provider) == ("deep/model", "xhigh", 50_000)
