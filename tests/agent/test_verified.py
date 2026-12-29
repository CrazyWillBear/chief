"""Verified sessions: the owner vouches for one, which guards it too."""

import pytest

from chief.agent.manager import VerifiedError
from chief.persistence.store import MessageStore
from tests.agent.test_session_tools import make_registry


@pytest.fixture
async def chat(store: MessageStore) -> MessageStore:
    """``web:a`` exists on the owner's own surface."""
    await store.ensure_session("web:a", "web")
    return store


async def test_verifying_guards_and_a_verified_session_stays_guarded(
    chat: MessageStore,
) -> None:
    _, manager = make_registry(chat)
    assert await manager.set_verified("web:a", True)
    assert await chat.verified("web:a") and await chat.shielded("web:a")

    with pytest.raises(VerifiedError, match="stays guarded"):
        await manager.set_shielded("web:a", False)
    assert await chat.shielded("web:a")

    assert await manager.set_verified("web:a", False)
    assert await manager.set_shielded("web:a", False)
    assert not await chat.verified("web:a") and not await chat.shielded("web:a")


async def test_only_a_session_on_the_owners_surfaces_can_be_verified(
    store: MessageStore,
) -> None:
    await store.ensure_session("+15550000002", "imessage")  # a stranger's 1:1
    _, manager = make_registry(
        store, audience=lambda channel, _thread: channel != "imessage"
    )
    with pytest.raises(VerifiedError, match="own surfaces"):
        await manager.set_verified("+15550000002", True)
    assert not await store.verified("+15550000002")
    assert not await store.shielded("+15550000002")


async def test_verifying_an_unknown_session_changes_nothing(chat: MessageStore) -> None:
    _, manager = make_registry(chat)
    assert not await manager.set_verified("web:nope", True)
    assert await chat.channel("web:nope") is None
