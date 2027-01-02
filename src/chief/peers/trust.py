"""How far a message between sessions is trusted: the card rule and its label."""

from typing import Literal

from chief.adapters.base import LEAD, PEER, SYSTEM
from chief.agent.reply_reminder import GROUP_CHAT
from chief.agent.squad_link import SquadLink
from chief.persistence.store import MessageStore
from chief.policy import Audience
from chief.provider.base import ToolCall
from chief.recipients import recipients_of
from chief.tools import ToolContext

SUBAGENT_PREFIX = "sub:"
# Calls that can store a message as the leader's words. They are allowed outright
# unless the judge decides a call that stores one (see ``stores_as_lead``).
LEAD_CAPABLE_TOOLS = frozenset({"squad", "squad_task", GROUP_CHAT})


async def _reaches_only_owner(
    store: MessageStore, audience: Audience, thread: str
) -> bool:
    """Report whether a thread's surface reaches only the owner."""
    # Fails closed: a thread with no row is not the owner's.
    channel = await store.channel(thread)
    return channel is not None and audience(channel, thread)


async def between_owner_threads(
    store: MessageStore, audience: Audience, call: ToolCall, context: ToolContext
) -> bool:
    """Report whether a call messages one of the owner's sessions from another.

    Args:
        store: Resolves a thread's channel.
        audience: Tells whether a thread's surface reaches only the owner.
        call: The tool call.
        context: Where it was made; a subagent's thread is its parent's.

    Returns:
        True for a ``send_msg`` whose two threads both reach only the owner.
    """
    if call.name != "send_msg":
        return False
    # A subagent's missing ``to`` is its parent, its default target.
    parent = context.thread_key if context.subagent is not None else None
    recipients = recipients_of(call.arguments, parent)
    # A message to a subagent extends its brief, so it is judged as the spawn
    # was (one to a run with more than its chat is carded first). Told by prefix,
    # as ``send`` routes: a session row can bear any name.
    if recipients is None or any(
        t.startswith(SUBAGENT_PREFIX) for t in recipients.threads
    ):
        return False
    if not await _reaches_only_owner(store, audience, context.thread_key):
        return False
    for thread in recipients.threads:
        if not await _reaches_only_owner(store, audience, thread):
            return False
    return True


async def owner_send_rule(
    store: MessageStore,
    audience: Audience,
    call: ToolCall,
    context: ToolContext,
    *,
    on: bool,
) -> Literal["ask", "on"] | None:
    """Say how a send from a chat with other people to the owner's chats is decided.

    Args:
        store: Resolves a thread's channel.
        audience: Tells whether a thread's surface reaches only the owner.
        call: The tool call.
        context: Where it was made; a subagent's thread is its parent's.
        on: Whether the owner set ``send_msg`` to On in that chat.

    Returns:
        ``ask`` when it reaches one of the owner's other chats, or can't be told
        not to: no hook may clear it. ``on`` when it reaches only those and the owner
        set sending to On. None for any other call: this rule doesn't decide it.
    """
    if call.name != "send_msg" or await _reaches_only_owner(
        store, audience, context.thread_key
    ):
        return None
    # With On, what can't be told is decided as ever, and never cleared outright.
    unsure: Literal["ask"] | None = None if on else "ask"
    recipients = recipients_of(call.arguments, context.thread_key)
    if recipients is None:
        return unsure
    owners: set[bool] = set()
    for thread in recipients.threads:
        if thread == context.thread_key:
            continue
        if thread.startswith(SUBAGENT_PREFIX):
            owners.add(False)
            continue
        channel = await store.channel(thread)
        if channel is None:
            return unsure
        owners.add(audience(channel, thread))
    if True not in owners:
        return None
    if not on:
        return "ask"
    # On is for the owner's chats: a copy to anyone else is decided as ever.
    return None if False in owners else "on"


async def send_refusal(
    store: MessageStore, squads: SquadLink, call: ToolCall, context: ToolContext
) -> str | None:
    """Say why a cut-off member's ``send_msg`` can never go; None when it may.

    The gate asks before any card: one would show which names exist, and ask the
    owner about a send the router refuses whatever they answer.

    Args:
        store: Says which sessions have messaged the caller.
        squads: The squad rules.
        call: The tool call.
        context: Where it was made.
    """
    if call.name != "send_msg" or not squads.cut_off(context.thread_key):
        return None
    to = recipients_of(call.arguments)
    # A subagent's is not checked: it extends the brief, so is judged.
    if to is None or any(t.startswith(SUBAGENT_PREFIX) for t in to.threads):
        return None
    for thread in to.threads:
        answering = await store.messaged(thread, context.thread_key)
        if problem := await squads.message_problem(
            context.thread_key, thread, answering=answering
        ):
            return problem
    return None


async def label_for(
    store: MessageStore, audience: Audience, squads: SquadLink, sender: str, to: str
) -> str:
    """Say who a message is stored as coming from, by who its sender is now.

    Everything a session sends another (a message, and whatever else wakes it)
    takes its label from here, never from the text.

    Args:
        store: Resolves the sender's channel.
        audience: Tells whether a thread's surface reaches only the owner.
        squads: The squad rules.
        sender: The sending session.
        to: The receiving session.

    Returns:
        ``SYSTEM`` when the sender's surface reaches a non-owner, so its text may
        be an outsider's; ``LEAD`` from a verified session, from a leader to its
        own member, or a proxy to a session it speaks for; else ``PEER``.
    """
    if not await _reaches_only_owner(store, audience, sender):
        return SYSTEM
    if await store.verified(sender) or await squads.instructs(sender, to):
        return LEAD
    return PEER


def as_result(label: str) -> str:
    """Cap a result's label at ``PEER``: a result is never stored as the leader's.

    A member's result, or a temporary session's, is its own words, so a verified
    session's ``LEAD`` label drops to ``PEER``. ``SYSTEM`` still stands.
    """
    return label if label == SYSTEM else PEER


async def _speaks_as_lead(store: MessageStore, squads: SquadLink, sender: str) -> bool:
    """Report whether a group chat post by ``sender`` is stored as the leader's words.

    A post takes its label from its author and reader (see ``label_for``): it is
    ``LEAD`` from a verified session, a leader, or a proxy for a session.
    """
    if await store.verified(sender):
        return True
    leaders = (await squads.leaders()).values()
    proxies = (await squads.proxies()).values()
    return sender in leaders or sender in proxies


async def stores_as_lead(
    store: MessageStore,
    audience: Audience,
    squads: SquadLink,
    call: ToolCall,
    context: ToolContext,
) -> bool:
    """Report whether a call stores a message as ``LEAD``, so the judge reads it.

    Args:
        store: Resolves the sender's channel and verification.
        audience: Tells whether a thread's surface reaches only the owner.
        squads: The squad rules.
        call: The tool call.
        context: Where it was made.

    Returns:
        True for a message to a session the caller labels ``LEAD`` (see
        :func:`label_for`); a squad join with a first message; a squad task
        create or update that sets its name or description, which is the text
        of its leader-labelled go mail; and a group chat post with text from a
        verified session, a leader or a proxy. A subagent's brief is not a stored
        message, so it is False.
    """
    sender = context.thread_key
    args = call.arguments
    if call.name == "send_msg":
        recipients = recipients_of(args)
        if recipients is None or any(
            t.startswith(SUBAGENT_PREFIX) for t in recipients.threads
        ):
            return False
        for thread in recipients.threads:
            if await label_for(store, audience, squads, sender, thread) == LEAD:
                return True
        return False
    if call.name == "squad":
        return args.get("action") in ("create", "add") and bool(args.get("message"))
    if call.name == "squad_task":
        sets_text = "name" in args or "description" in args
        return args.get("action") in ("create", "update") and sets_text
    if call.name == GROUP_CHAT:
        return bool(args.get("text")) and await _speaks_as_lead(store, squads, sender)
    return False
