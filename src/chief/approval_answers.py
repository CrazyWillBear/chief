"""What an answer to an approval card can be, and reading one from typed text."""

import re
from enum import Enum


class Approval(Enum):
    """The owner's answer to an approval card."""

    DENY = "deny"
    ONCE = "once"  # approve this one call
    ALWAYS = "always"  # approve and stop asking about this tool (#187)


# "always" must be checked before the plain yes-set so it wins.
_ALWAYS_ANSWERS = frozenset({"always", "always allow", "a", "aa"})
_YES_ANSWERS = frozenset({"yes", "y", "approve", "approved", "ok"})
DENY_ANSWERS = frozenset({"no", "n", "deny"})

_NUMBERED = re.compile(r"^\s*([a-z]+)\s+#?(\d+)\s*$", re.IGNORECASE)


def parse_answer(text: str) -> Approval:
    """Map a free-text card answer to an Approval; anything unclear denies.

    Args:
        text: The owner's reply to the card.

    Returns:
        ``ALWAYS`` or ``ONCE`` for a clear yes, otherwise ``DENY``.
    """
    answer = text.strip().lower()
    if answer in _ALWAYS_ANSWERS:
        return Approval.ALWAYS
    if answer in _YES_ANSWERS:
        return Approval.ONCE
    return Approval.DENY


def parse_numbered(text: str) -> tuple[Approval, int] | None:
    """Read ``yes N`` / ``no N`` / ``always N`` (``#N`` too) as a card answer.

    Args:
        text: An inbound message.

    Returns:
        The verdict and card number, or None when the text is anything else.
    """
    match = _NUMBERED.match(text)
    if match is None:
        return None
    word = match[1].lower()
    if word not in _ALWAYS_ANSWERS | _YES_ANSWERS | DENY_ANSWERS:
        return None
    return parse_answer(word), int(match[2])
