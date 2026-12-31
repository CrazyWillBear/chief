"""Helpers for the session tool's MCP glob actions (mcp / mcp_hide)."""

import json
from collections.abc import Sequence
from functools import partial
from typing import Literal

from chief.approvals import Approval
from chief.card_frame import CallQuestion
from chief.gate import AskApproval
from chief.gate_text import NO, YES, numbered_answers
from chief.tools import ToolContext, matches

GLOBS_ERROR = "error: mcp must be a list of non-empty glob strings"


def parse_globs(mcp: object) -> tuple[str, ...] | None | str:
    """Parse the tool's ``mcp`` argument.

    Args:
        mcp: The raw argument.

    Returns:
        The stripped globs, None when omitted, or the error text when malformed.
    """
    # A bare string would iterate into one-char globs, `*` among them.
    if mcp is None:
        return None
    if not (
        isinstance(mcp, list) and all(isinstance(g, str) and g.strip() for g in mcp)
    ):
        return GLOBS_ERROR
    return tuple(g.strip() for g in mcp)


def unmatched_note(globs: tuple[str, ...], names: set[str], kind: str) -> str:
    """Note the globs that match none of ``names``.

    Args:
        globs: The thread's current globs.
        names: The tool names they should match.
        kind: Label for those tools in the note.

    Returns:
        The note, or an empty string when every glob matches.
    """
    # A note, not a refusal: the server may not have connected yet.
    unmatched = [g for g in globs if not any(matches(t, (g,)) for t in names)]
    if not unmatched:
        return ""
    return (
        f" (matches no {kind} tool: {', '.join(unmatched)} — globs are "
        "over full names like mcp_<server>_<tool>)"
    )


#: The refusal of a show list that would hide from the owner what it matches.
PLAIN_GLOBS = (
    "error: a show list can't have [ or ?, as its card could not say plainly what it "
    "gives; use full names, or * after mcp_<server>_"
)
_NAMED = 10  # tools a card names before "and N more"


def show_note(newly: Sequence[str], globs: Sequence[str], other_people: bool) -> str:
    """Say on a show card what the new list gives.

    Args:
        newly: The opt-in tools the session would be offered and isn't now.
        globs: The new list.
        other_people: Whether the session's chat reaches anyone but the owner.
    """
    names = ", ".join(json.dumps(name)[1:-1] for name in newly[:_NAMED])
    if len(newly) > _NAMED:
        names += f" and {len(newly) - _NAMED} more"
    note = f"It newly offers {names or 'nothing now'}."
    if any("*" in glob for glob in globs):
        note += " Tools added later that match a pattern come too."
    if other_people:
        note += " Other people are in this chat."
    return note


# Each glob action's wording: its gerund for the card text, its card title.
_ACTIONS = {"hide": ("hiding", "Hide"), "show": ("showing", "Show")}
GlobAction = Literal["hide", "show"]


def glob_question(
    target: str,
    globs: tuple[str, ...],
    card_id: int,
    action: GlobAction,
    note: str = "",
) -> str:
    """The approval-card text for a thread's new hide or show list.

    Args:
        target: The thread whose list changes.
        globs: Its new globs.
        card_id: The card's number.
        action: Which list changes.
        note: What the change does, if there is more to say.

    Returns:
        The card question.
    """
    doing, title = _ACTIONS[action]
    # json.dumps escapes newlines, so no glob can forge its own answer line.
    return CallQuestion(
        f"approve {doing} MCP tools in session {json.dumps(target)} (#{card_id})? "
        f"new {action} list: {json.dumps(list(globs))}{note and f'. {note}'}\n"
        f"{numbered_answers(card_id, (YES, NO))}",
        tool="session",
        title=f"{title} these tools?",
        args={"session": target, f"new {action} list": list(globs)},
        note=note,
    )


async def approve_glob_change(
    ask: AskApproval | None,
    context: ToolContext,
    target: str,
    globs: tuple[str, ...],
    action: GlobAction,
    note: str = "",
) -> bool:
    """Ask the owner to approve a thread's new hide or show list.

    Args:
        ask: The shared approval-card path, if wired.
        context: The calling session's context.
        target: The thread whose list changes.
        globs: Its new globs.
        action: Which list changes.
        note: See :func:`glob_question`.

    Returns:
        Whether the owner approved.
    """
    # `session` itself is often always-allowed, so the gate alone would never
    # card this; no asker wired means refuse, not a silent yes.
    if ask is None:
        return False
    # ALWAYS has nothing to persist here — treat it as this one yes.
    return (
        await ask(
            context,
            partial(glob_question, target, globs, action=action, note=note),
            f"change which tools a session {action}s",
        )
        is not Approval.DENY
    )
