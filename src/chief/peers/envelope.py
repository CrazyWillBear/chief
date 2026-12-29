"""The peer message envelope and how a receiver sees it.

A plain envelope, not an A2A Task (PRD #308): ``{id, from, to, reply_to?,
text}``, text only. It would sit inside a Task unchanged if a network
transport ever arrives. The receiver reads the header to learn who sent it and
which id to answer with ``reply_to``. Keep the header shape stable: core skills
(e.g. relaying a forwarded note back to its sender) key on it.
"""

import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass

from chief.persistence.models import PeerMessageRow
from chief.policy import frame_untrusted, unframe_untrusted


@dataclass(frozen=True)
class PeerMessage:
    """One message between two sessions (or a subagent and its parent).

    ``squad_key`` names the squad a member's stop or finish is news of; it is
    stored but never rendered.
    """

    id: str
    sender: str
    to: str
    text: str
    reply_to: str | None = None
    squad_key: str | None = None


def new_id() -> str:
    """Mint a fresh message id of the form ``m-<8 hex>``."""
    return f"m-{secrets.token_hex(4)}"


def copies_of(to: object, cc: object = (), bcc: object = ()) -> list[str]:
    """Name the distinct sessions a send copies to: ``to``, then ``cc``, then ``bcc``.

    A session named twice, or on both ``to`` and ``bcc``, is named once, under the
    first list it appears in. Anything that is not a thread key is dropped, so a
    malformed call names none.

    Args:
        to: The ``to`` argument.
        cc: The ``cc`` argument; ignored unless it is a list.
        bcc: The ``bcc`` argument; ignored unless it is a list.

    Returns:
        Each thread key once, in order.
    """
    extra = [t for lst in (cc, bcc) if isinstance(lst, list) for t in lst]
    return list(dict.fromkeys(t for t in [to, *extra] if isinstance(t, str)))


def addressing_of(to: str, cc: Sequence[str] = (), blind: bool = False) -> str:
    """Say who a copy went to, for its header; nothing for a lone recipient.

    Args:
        to: The message's ``to``.
        cc: The message's ``cc`` threads, as sent.
        blind: Whether this copy went by ``bcc``; its header then says so, and
            names only ``to`` and ``cc``, never the other blind copies.

    Returns:
        ``, to <to>, cc <a>, <b>`` (and ``, you were bcc'd``) or the empty string.
    """
    names = copies_of(to, cc)
    if len(names) < 2 and not blind:
        return ""
    parts = [f"to {names[0]}"]
    if names[1:]:
        parts.append(f"cc {', '.join(names[1:])}")
    if blind:
        parts.append("you were bcc'd")
    return ", " + ", ".join(parts)


def mail_row(message: PeerMessage, rendered: str, label: str) -> PeerMessageRow:
    """Build the stored row for a message, unread until its receiver reads it.

    Args:
        message: The message; its ``to`` is the receiving thread.
        rendered: The enveloped text the receiver reads.
        label: Who the receiver's transcript says it is from.

    Returns:
        A new, unsaved ``peer_messages`` row.
    """
    return PeerMessageRow(
        id=message.id,
        sender=message.sender,
        recipient=message.to,
        text=rendered,
        reply_to=message.reply_to,
        sender_label=label,
        created_at=time.time(),
        squad_key=message.squad_key,
    )


def session_label(thread_key: str, lead: bool = False) -> str:
    """Name a session sender for the message header.

    Args:
        thread_key: The sending session's thread_key.
        lead: Whether the sender speaks for the owner (a verified session or a
            squad's leader); the header then says so.

    Returns:
        The header label.
    """
    speaks = ", which speaks for the owner" if lead else ""
    return f"session {thread_key}{speaks}"


def subagent_label(run_id: str, agent_name: str) -> str:
    """Name a subagent sender for the message header.

    Args:
        run_id: The subagent's run id.
        agent_name: The subagent's agent name.

    Returns:
        The header label.
    """
    return f"subagent {run_id} ({agent_name})"


def body_of(rendered: str, untrusted: bool = False) -> str:
    """Read a rendered message's body back, without its header and end lines.

    Args:
        rendered: What :func:`render` returned, with no warning appended.
        untrusted: Whether it was rendered ``untrusted``, so its frame comes off too.

    Returns:
        The body the sender wrote.
    """
    body = rendered.split("\n", 1)[1].rsplit("\n[end message ", 1)[0]
    return unframe_untrusted(body) if untrusted else body


def render(
    message: PeerMessage,
    label: str,
    warning: str | None = None,
    untrusted: bool = False,
    answer: str | None = None,
    addressing: str = "",
) -> str:
    """Render the text a receiver gets as its turn input or injected message.

    Args:
        message: The message to render.
        label: The sender's header label.
        warning: Loop warning to append after the frame, if any.
        untrusted: Whether the sender's thread reaches a non-owner, so the body
            may carry injected text; wraps it in the nonce frame a monitor
            wake gets.
        answer: A plain line saying how to answer, placed after the frame.
        addressing: Who else the message went to, from :func:`addressing_of`.

    Returns:
        ``[message m-… from <label> re m-…]``, the body, ``[end message m-…]``,
        then the answer line and any warning (code's, so outside the frame).
    """
    regarding = f" re {message.reply_to}" if message.reply_to else ""
    # The close marker carries the id, minted after the sender wrote its text,
    # so a body can't fake its end and forge a second header.
    body = frame_untrusted(message.text) if untrusted else message.text
    text = (
        f"[message {message.id} from {label}{addressing}{regarding}]\n{body}\n"
        f"[end message {message.id}]"
    )
    for extra in (answer, warning):
        if extra:
            text += f"\n{extra}"
    return text
