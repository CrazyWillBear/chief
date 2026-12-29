"""How far a message between sessions is trusted: the card rule and its label."""

from chief.adapters.base import LEAD, PEER, SYSTEM
from chief.agent.squad_link import SquadLink
from chief.persistence.store import MessageStore
from chief.policy import Audience
from chief.provider.base import ToolCall
from chief.tools import ToolContext

SUBAGENT_PREFIX = "sub:"
# Calls that can store a message as the leader's words. A board write's mail
# carries the squad leader's label whoever makes the call, so any squad member
# may trigger it; these are judged whenever the caller sits in a squad.
SQUAD_BOARD_TOOLS = frozenset({"squad_task", "squad_post"})
# Tools that can store a leader's message; allowed outright unless the judge
# decides a call that does.
LEAD_CAPABLE_TOOLS = frozenset({"squad", "schedule", "monitor"}) | SQUAD_BOARD_TOOLS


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
    to = call.arguments.get("to")
    if not to and context.subagent is not None:
        to = context.thread_key  # the parent, a subagent's default target
    # A message to a subagent extends its brief, so it is judged as the spawn
    # was. Told by prefix, as ``send`` routes: a session row can bear any name.
    if not isinstance(to, str) or to.startswith(SUBAGENT_PREFIX):
        return False
    return await _reaches_only_owner(
        store, audience, context.thread_key
    ) and await _reaches_only_owner(store, audience, to)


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


def _receiver(call: ToolCall) -> object:
    """The session a call messages, or None if it messages nobody."""
    args = call.arguments
    if call.name == "send_msg":
        return args.get("to")
    if call.name == "squad":
        creates = args.get("action") in ("create", "add") and not args.get("lead_self")
        return args.get("session") if creates else None
    if call.name in ("schedule", "monitor"):
        return args.get("target_session")
    return None


async def stores_as_lead(
    store: MessageStore,
    audience: Audience,
    squads: SquadLink,
    call: ToolCall,
    context: ToolContext,
) -> bool:
    """Report whether a call stores a message to another session as ``LEAD``.

    Args:
        store: Resolves the sender's channel and verification.
        audience: Tells whether a thread's surface reaches only the owner.
        squads: The squad rules.
        call: The tool call.
        context: Where it was made.

    Returns:
        True for a board write from inside a squad, or a message, squad join or
        scheduled or monitored wake aimed at a session that the caller labels as
        ``LEAD`` (see :func:`label_for`). A subagent's brief is not a stored
        message, so it is False.
    """
    sender = context.thread_key
    if call.name in SQUAD_BOARD_TOOLS:
        return await squads.seat(sender) is not None
    to = _receiver(call)
    if not isinstance(to, str) or to.startswith(SUBAGENT_PREFIX):
        return False
    return await label_for(store, audience, squads, sender, to) == LEAD
