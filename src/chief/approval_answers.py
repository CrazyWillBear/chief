"""What an answer to an approval card can be, and reading one from typed text."""

import re
from enum import Enum


class Approval(Enum):
    """The owner's answer to an approval card."""

    DENY = "deny"
    ONCE = "once"  # approve this one call
    HERE = "here"  # approve and stop asking about this tool in this chat
    EVERYWHERE = "everywhere"  # ... in every chat, saved to the config


# "always everywhere" is checked before "always" so the longer phrase wins.
_EVERYWHERE_ANSWERS = frozenset({"always everywhere"})
_ALWAYS_ANSWERS = frozenset({"always", "always allow", "always here", "a", "aa"})
_YES_ANSWERS = frozenset({"yes", "y", "approve", "approved", "ok"})
DENY_ANSWERS = frozenset({"no", "n", "deny"})
_NUMBERED_WORDS = _EVERYWHERE_ANSWERS | _ALWAYS_ANSWERS | _YES_ANSWERS | DENY_ANSWERS

_NUMBERED = re.compile(r"^\s*([a-z]+(?: [a-z]+)?)\s+#?(\d+)\s*$", re.IGNORECASE)


def parse_answer(text: str) -> Approval:
    """Map a free-text card answer to an Approval; anything unclear denies.

    Args:
        text: The owner's reply to the card.

    Returns:
        ``EVERYWHERE``, ``HERE`` or ``ONCE`` for a clear yes, otherwise ``DENY``.
    """
    answer = text.strip().lower()
    if answer in _EVERYWHERE_ANSWERS:
        return Approval.EVERYWHERE
    if answer in _ALWAYS_ANSWERS:
        return Approval.HERE
    if answer in _YES_ANSWERS:
        return Approval.ONCE
    return Approval.DENY


def parse_numbered(text: str) -> tuple[Approval, int] | None:
    """Read ``yes N`` / ``no N`` / ``always N`` / ``always everywhere N`` as an answer.

    Args:
        text: An inbound message.

    Returns:
        The verdict and card number, or None when the text is anything else.
    """
    match = _NUMBERED.match(text)
    if match is None:
        return None
    word = " ".join(match[1].lower().split())
    if word not in _NUMBERED_WORDS:
        return None
    return parse_answer(word), int(match[2])
