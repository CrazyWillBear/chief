"""Who a message between sessions is stored as coming from."""

from chief.adapters.base import LEAD, PEER, SYSTEM
from chief.agent.squad_link import NoSquads
from chief.peers.trust import label_for
from chief.persistence.store import MessageStore


def on_web(channel: str, _thread: str) -> bool:
    """Tell whether a surface reaches only the owner: web does, iMessage does not."""
    return channel == "web"


async def test_a_verified_session_speaks_as_the_lead(store: MessageStore) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    label = await label_for(store, on_web, NoSquads(), "web:a", "web:b")
    assert label == PEER
    await store.set_verified("web:a", True)
    label = await label_for(store, on_web, NoSquads(), "web:a", "web:b")
    assert label == LEAD


async def test_a_verified_session_off_the_owners_surfaces_is_still_system(
    store: MessageStore,
) -> None:
    await store.ensure_session("+15550000002", "imessage")
    await store.set_verified("+15550000002", True)
    label = await label_for(store, on_web, NoSquads(), "+15550000002", "web:b")
    assert label == SYSTEM
