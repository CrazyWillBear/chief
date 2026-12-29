"""The owner's card for an agent's delete or clear of a session it made, unasked.

An agent may wipe a session it created itself, unless the owner has since typed
into it. Any other unguarded session's wipe needs the owner's card.
"""

from chief.agent.manager import SessionManager
from chief.agent.session_spec import SESSION_SPEC
from chief.gate import WipeRule
from chief.provider.base import ToolCall
from chief.tools import ToolContext

WIPE_RULE = "session_wipe"


def session_wipe_rule(manager: SessionManager) -> WipeRule:
    """Build the gate's rule that carding an agent's wipe of a session it did not make.

    Args:
        manager: The session manager that knows each session's maker and guard.
    """

    async def rule(call: ToolCall, context: ToolContext) -> str | None:
        if call.name != SESSION_SPEC.name:
            return None
        if call.arguments.get("action") not in ("delete", "clear"):
            return None
        thread_key = call.arguments.get("thread_key")
        if not isinstance(thread_key, str) or await manager.channel(thread_key) is None:
            return None
        if await manager.shielded(thread_key):
            return None  # the wipe is refused outright; there is nothing to card
        if await manager.squads.reach_problem(
            context.thread_key, thread_key, wipes=True
        ):
            return None  # the squad rules refuse it; nothing to card
        if await manager.made_unasked(thread_key, context.thread_key):
            return None
        return WIPE_RULE

    return rule
