"""The peer message envelope and how a receiver sees it.

A plain envelope, not an A2A Task (PRD #308): ``{id, from, to, reply_to?,
text}``, text only. It would sit inside a Task unchanged if a network
transport ever arrives. The receiver reads the header to learn who sent it and
which id to answer with ``reply_to``. Keep the header shape stable: core skills
(e.g. relaying a forwarded note back to its sender) key on it.
"""

import re
import secrets
import time
from dataclasses import dataclass
from typing import NamedTuple

from chief.persistence.models import DirectRow, PeerMessageRow
from chief.policy import frame_untrusted, unframe_untrusted
from chief.recipients import Recipients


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
    copy_id: str | None = None
    tell_on_stop: bool = False

    @property
    def row_id(self) -> str:
        """The id of this message's stored row: its own copy's, else ``id``."""
        return self.copy_id or self.id


def new_id() -> str:
    """Mint a fresh message id of the form ``m-<8 hex>``."""
    return f"m-{secrets.token_hex(4)}"


# The sender label of chief's own mail, which a chat shows as a notice.
CHIEF = "chief"

# A message id :func:`new_id` minted (``m-``), or a group post's (``p-``).
REPLY_ID = r"[mp]-[0-9a-f]{8}"


def is_reply_id(reply_to: str | None) -> bool:
    """Say whether a ``reply_to`` is absent or an id a session may be shown.

    Free text is refused: a header prints ``reply_to`` outside the untrusted frame.
    """
    return reply_to is None or re.fullmatch(REPLY_ID, reply_to) is not None


def addressing_of(recipients: Recipients, blind: bool = False) -> str:
    """Say who a copy went to, for its header; nothing for a lone recipient.

    Args:
        recipients: The whole send's recipients, as sent.
        blind: Whether this copy went by ``bcc``; its header then says so, and
            names only ``to`` and ``cc``, never the other blind copies.

    Returns:
        ``, to <a>, <b>, cc <c>`` (and ``, you were bcc'd``) or the empty string.
    """
    if len(recipients.visible) < 2 and not blind:
        return ""
    parts = [f"to {', '.join(recipients.to)}"]
    if recipients.cc:
        parts.append(f"cc {', '.join(recipients.cc)}")
    if blind:
        parts.append("you were bcc'd")
    return ", " + ", ".join(parts)


def direct_row(
    message_id: str,
    sender: str,
    recipients: Recipients,
    text: str,
    squad_key: str,
) -> DirectRow:
    """Build the owner's log row for one send, with every recipient named.

    Args:
        message_id: The send's shared id.
        sender: The session that sent it.
        recipients: Who it went to, under ``to``, ``cc`` and ``bcc``.
        text: The message body as the sender wrote it.
        squad_key: The squad this row is logged under.

    Returns:
        A new, unsaved ``squad_direct_log`` row.
    """
    return DirectRow(
        message_id=message_id,
        sender=sender,
        recipients={
            "to": list(recipients.to),
            "cc": list(recipients.cc),
            "bcc": list(recipients.bcc),
        },
        text=text,
        created_at=time.time(),
        squad_key=squad_key,
    )


def mail_row(
    message: PeerMessage, rendered: str, label: str, *, note: bool = False
) -> PeerMessageRow:
    """Build the stored row for a message, unread until its receiver reads it.

    Args:
        message: The message; its ``to`` is the receiving thread.
        rendered: The enveloped text the receiver reads.
        label: Who the receiver's transcript says it is from.
        note: A note for a leader: read at its next turn, but it starts no turn
            and is not unread for a wake.

    Returns:
        A new, unsaved ``peer_messages`` row.
    """
    return PeerMessageRow(
        id=message.row_id,
        sender=message.sender,
        recipient=message.to,
        text=rendered,
        reply_to=message.reply_to,
        sender_label=label,
        created_at=time.time(),
        squad_key=message.squad_key,
        tell_on_stop=message.tell_on_stop or None,
        wake=False if note else None,
    )


# The header says a lead speaks for the owner; the chat line drops it.
SPEAKS_FOR_OWNER = ", which speaks for the owner"


def session_label(thread_key: str, lead: bool = False) -> str:
    """Name a session sender for the message header.

    Args:
        thread_key: The sending session's thread_key.
        lead: Whether the sender speaks for the owner (a verified session or a
            squad's leader); the header then says so.

    Returns:
        The header label.
    """
    speaks = SPEAKS_FOR_OWNER if lead else ""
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
        rendered: What :func:`render` returned, warning or not.
        untrusted: Whether it was rendered ``untrusted``, so its frame comes off too.

    Returns:
        The body the sender wrote.
    """
    # The last end line is the message's own: a warning follows it.
    body = rendered.split("\n", 1)[1].rsplit("\n[end message ", 1)[0]
    return unframe_untrusted(body) if untrusted else body


class MailView(NamedTuple):
    """A direct message as a chat shows it.

    Attributes:
        sender: The sending thread's key, or a subagent's label.
        body: The text the sender wrote.
        notice: Whether chief itself sent it (a stop, a finish), not a session.
    """

    sender: str
    body: str
    notice: bool


# The header :func:`render` writes. Its addressing and reply id are captured
# apart from the sender, so a chat shows only who sent it.
_HEADER = re.compile(
    rf"\[message \S+ from (?P<label>{CHIEF}|session .*?|subagent .*?)"
    r"(?P<addressing>, (?:to |cc |you were bcc'd).*?)?"
    rf"(?: re {REPLY_ID})?\]"
)


def mail_view(rendered: str) -> MailView | None:
    """Read a direct message for its chat: who sent it, and its body.

    Args:
        rendered: What :func:`render` returned, warning or not; any other text
            (a group chat block) is not mail.

    Returns:
        The message as a :class:`MailView`. None for the owner's mail, which
        stays an owner message, and for text that is not a message.
    """
    match = _HEADER.fullmatch(rendered.split("\n", 1)[0])
    if match is None:
        return None
    label = match["label"]
    body = body_of(rendered)
    if body.startswith("[untrusted content "):
        body = unframe_untrusted(body)
    sender = label.removeprefix("session ").removesuffix(SPEAKS_FOR_OWNER)
    return MailView(sender, body, notice=label == CHIEF)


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
