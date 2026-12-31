"""What a squad member and its leader are told about a held call.

A check that trips on a member's call holds it: the owner sees no card until the
leader escalates it. These texts reach the member as tool results and the leader
as a message from chief.
"""

import json

from chief.gate_text import HELD, leader_call_text
from chief.policy import frame_untrusted
from chief.provider.base import ToolCall

# The leader decides on what it reads, so it sees far more than an announce line.
_CALL_LIMIT = 2_000


def held_text(card_id: int, reason: str) -> str:
    """Build the immediate result of a held call.

    Args:
        card_id: The call's number.
        reason: Why it was held, if the hook said.

    Returns:
        The text for the member.
    """
    why = f" because of: {reason}" if reason else ""
    return (
        f"{HELD}{card_id}){why}. It has not run. Your squad's leader was notified "
        "and may message you another way to do it, or ask the owner to approve it; "
        "you'll be told the result. Do not retry it or reach the same effect "
        "another way on your own; carry on with any work that does not need it."
    )


def held_notice(
    call: ToolCall, reason: str, network: str | None = None, *, apps: bool = False
) -> str:
    """Describe a held call for the leader.

    Args:
        call: The call.
        reason: Why it was held, if the hook said.
        network: The folder it would run in, for a call that asks for network access.
        apps: Whether it asks to make other apps act too.

    Returns:
        The call, its arguments cut if very long, any network request, and the reason.
    """
    lines = [f"call: {leader_call_text(call, _CALL_LIMIT)}"]
    if network is not None:
        # Quoted, so a folder's name can't forge a line.
        folder = json.dumps(network)
        wants = "to control other apps, with" if apps else "for"
        lines.append(f"network: it asks {wants} network access, to run in {folder}")
    lines.append(f"why: {reason or 'no reason given'}")
    return "\n".join(lines)


def leader_notice(
    member: str, card_id: int, notice: str, *, outside: bool = False
) -> str:
    """Build the message that tells a leader about a member's held call.

    Args:
        member: The member's thread key.
        card_id: The call's number.
        notice: The call and reason, from :func:`held_notice`.
        outside: Whether the member's chat has someone other than the owner in it.
            Then the call is that person's words, so it is framed as untrusted text.

    Returns:
        The message, with what the leader can do about it.
    """
    name = _line(member)
    body = frame_untrusted(notice) if outside else notice
    return (
        f"A risk check stopped a call by your squad's member {name}. It is held "
        f"as #{card_id} and has not run.\n{body}\n"
        f"Either message {name} another way to do it (send_msg), or ask the owner "
        f"to approve this exact call: squad action=escalate id={card_id}, with an "
        "optional note. You can't approve it: only the owner can approve."
    )


def leader_expired(member: str, card_id: int) -> str:
    """Build the message that tells a leader a held call ran out of time.

    Args:
        member: The member's thread key.
        card_id: The call's number.

    Returns:
        The message.
    """
    return (
        f"The held call #{card_id} by {_line(member)} expired: nobody escalated it "
        "within 48h, so it did not run."
    )


def leader_dropped(
    member: str, card_id: int, call: str, *, outside: bool = False
) -> str:
    """Build the message that tells a leader a restart cut a held call short.

    Args:
        member: The member's thread key.
        card_id: The call's number.
        call: The call, by tool name and arguments.
        outside: Whether the member's chat has someone other than the owner in it;
            then the call is framed as untrusted text, as in :func:`leader_notice`.

    Returns:
        The message.
    """
    shown = frame_untrusted(_line(call)) if outside else _line(call)
    return (
        f"The held call #{card_id} by {_line(member)} did not run: chief restarted "
        f"before the owner answered it. The call was:\n{shown}\n"
        "If it is still wanted, have the member try it again."
    )


def held_still_pending(card_id: int) -> str:
    """Build the answer for a call its leader has not escalated.

    Args:
        card_id: The call's number.

    Returns:
        The text for the member.
    """
    return (
        f"held #{card_id}: your squad's leader was notified and has not asked the "
        "owner; the call has not run."
    )


def _line(name: str) -> str:
    return " ".join(name.split())
