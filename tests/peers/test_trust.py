"""Who a message between sessions is stored as coming from."""

import pytest

from chief.adapters.base import LEAD, PEER, SYSTEM
from chief.agent.squad_link import NoSquads
from chief.peers.trust import (
    between_owner_threads,
    label_for,
    owner_send_rule,
    stores_as_lead,
)
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolContext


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


async def test_a_send_stores_as_lead_only_from_a_verified_session(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    call = ToolCall(id="1", name="send_msg", arguments={"to": "web:b", "text": "hi"})
    context = ToolContext("web:a", "web")
    assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
    await store.set_verified("web:a", True)
    assert await stores_as_lead(store, on_web, NoSquads(), call, context)


async def test_a_send_to_a_subagent_or_nobody_is_not_a_lead_message(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.set_verified("web:a", True)
    context = ToolContext("web:a", "web")
    to_sub = ToolCall(id="1", name="send_msg", arguments={"to": "sub:web:a:x"})
    no_to = ToolCall(id="2", name="send_msg", arguments={"text": "hi"})
    assert not await stores_as_lead(store, on_web, NoSquads(), to_sub, context)
    assert not await stores_as_lead(store, on_web, NoSquads(), no_to, context)


async def test_a_squad_join_with_a_message_is_judged_whoever_adds(
    store: MessageStore,
) -> None:
    context = ToolContext("web:a", "web")
    add = {"action": "add", "session": "web:c", "message": "hi"}
    create = {"action": "create", "name": "s", "message": "hi"}
    for arguments in (add, create):
        call = ToolCall(id="1", name="squad", arguments=arguments)
        assert await stores_as_lead(store, on_web, NoSquads(), call, context)
    bare = ToolCall(
        id="2", name="squad", arguments={"action": "add", "session": "web:c"}
    )
    remove = ToolCall(
        id="3", name="squad", arguments={"action": "remove", "session": "web:c"}
    )
    assert not await stores_as_lead(store, on_web, NoSquads(), bare, context)
    assert not await stores_as_lead(store, on_web, NoSquads(), remove, context)


async def test_a_task_that_sets_text_is_judged_but_finishing_is_not(
    store: MessageStore,
) -> None:
    context = ToolContext("web:a", "web")
    text = {"action": "create", "name": "draft", "description": "write it"}
    finish = {"action": "update", "number": 1, "status": "done", "note": "ok"}
    listing = {"action": "list"}
    for arguments, judged in ((text, True), (finish, False), (listing, False)):
        call = ToolCall(id="1", name="squad_task", arguments=arguments)
        assert await stores_as_lead(store, on_web, NoSquads(), call, context) is judged


async def test_a_post_is_judged_only_from_a_verified_session_without_a_squad(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    context = ToolContext("web:a", "web")
    post = ToolCall(id="1", name="group_chat", arguments={"text": "done"})
    read = ToolCall(id="2", name="group_chat", arguments={})
    assert not await stores_as_lead(store, on_web, NoSquads(), post, context)
    await store.set_verified("web:a", True)
    assert await stores_as_lead(store, on_web, NoSquads(), post, context)
    assert not await stores_as_lead(store, on_web, NoSquads(), read, context)


async def test_a_schedule_or_monitor_stores_nothing_as_lead(
    store: MessageStore,
) -> None:
    await store.set_verified("web:a", True)
    context = ToolContext("web:a", "web")
    for name in ("schedule", "monitor"):
        call = ToolCall(id="1", name=name, arguments={"target_session": "web:b"})
        assert not await stores_as_lead(store, on_web, NoSquads(), call, context)


async def test_a_send_is_owner_only_only_if_every_copy_is(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    await store.ensure_session("cli:c", "cli")
    context = ToolContext("web:a", "web")
    alone = ToolCall(id="1", name="send_msg", arguments={"to": "web:b", "text": "hi"})
    copied = ToolCall(
        id="2",
        name="send_msg",
        arguments={"to": "web:b", "cc": ["cli:c"], "text": "hi"},
    )
    blind = ToolCall(
        id="3",
        name="send_msg",
        arguments={"to": "web:b", "bcc": ["cli:c"], "text": "hi"},
    )
    assert await between_owner_threads(store, on_web, alone, context)
    assert not await between_owner_threads(store, on_web, copied, context)
    assert not await between_owner_threads(store, on_web, blind, context)


class _LeadsWebC(NoSquads):
    """A squad link in which the caller leads web:c and nothing else."""

    async def instructs(self, caller: str, target: str) -> bool:
        return target == "web:c"


async def test_a_send_with_a_cc_or_bcc_is_lead_when_any_copy_is(
    store: MessageStore,
) -> None:
    for thread in ("web:a", "web:b", "web:c"):
        await store.ensure_session(thread, "web")
    context = ToolContext("web:a", "web")
    call = ToolCall(
        id="1",
        name="send_msg",
        arguments={"to": "web:b", "cc": ["web:c"], "text": "hi"},
    )
    assert not await stores_as_lead(store, on_web, NoSquads(), call, context)
    assert await stores_as_lead(store, on_web, _LeadsWebC(), call, context)
    blind = ToolCall(
        id="2",
        name="send_msg",
        arguments={"to": "web:b", "bcc": ["web:c"], "text": "hi"},
    )
    assert await stores_as_lead(store, on_web, _LeadsWebC(), blind, context)


@pytest.mark.parametrize(
    ("to", "asks", "when_on"),
    [
        ("web:a", "ask", "on"),
        (["web:a", "+15550000003"], "ask", None),
        ("web:nobody", "ask", None),
        (7, "ask", None),
        ("+15550000003", None, None),
        ("+15550000002", None, None),
        ("sub:+15550000002:x", None, None),
    ],
    ids=["owner", "mixed", "unknown", "malformed", "stranger", "itself", "subagent"],
)
async def test_a_send_from_a_chat_with_others_asks_when_it_reaches_the_owners(
    store: MessageStore, to: object, asks: str | None, when_on: str | None
) -> None:
    await store.ensure_session("web:a", "web")
    for outsider in ("+15550000002", "+15550000003"):
        await store.ensure_session(outsider, "imessage")
    call = ToolCall(id="1", name="send_msg", arguments={"to": to, "text": "hi"})
    context = ToolContext("+15550000002", "imessage")
    assert await owner_send_rule(store, on_web, call, context, on=False) == asks
    assert await owner_send_rule(store, on_web, call, context, on=True) == when_on


async def test_the_send_rule_is_only_for_sends_from_chats_with_others(
    store: MessageStore,
) -> None:
    await store.ensure_session("web:a", "web")
    await store.ensure_session("web:b", "web")
    await store.ensure_session("+15550000002", "imessage")
    send = ToolCall(id="1", name="send_msg", arguments={"to": "web:a", "text": "hi"})
    other = ToolCall(id="2", name="shell", arguments={"command": "ls"})
    mine, theirs = ToolContext("web:b", "web"), ToolContext("+15550000002", "imessage")
    assert await owner_send_rule(store, on_web, send, mine, on=False) is None
    assert await owner_send_rule(store, on_web, other, theirs, on=False) is None
