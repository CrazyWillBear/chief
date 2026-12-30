"""Who a ``send_msg`` call goes to: its ``to``, ``cc`` and ``bcc`` threads.

One reader for the arguments, so the gate, the trust rule and the router all
agree on the recipients.
"""

from collections.abc import Mapping
from dataclasses import dataclass

# The tool that answers in the chat it is called from, so it names no recipient.
REPLY = "reply"


@dataclass(frozen=True)
class Recipients:
    """The sessions one send goes to: ``to``, then ``cc``, then ``bcc``.

    Each session is named once, under the first list it appears in, so a session
    on ``to`` and ``bcc`` is a visible recipient.
    """

    to: tuple[str, ...]
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()

    @property
    def visible(self) -> tuple[str, ...]:
        """The sessions a copy names in its header: ``to`` then ``cc``."""
        return (*self.to, *self.cc)

    @property
    def threads(self) -> tuple[str, ...]:
        """Every session that gets a copy, in order."""
        return (*self.visible, *self.bcc)


def recipients_of(
    arguments: Mapping[str, object], default: str | None = None
) -> Recipients | None:
    """Turn a ``send_msg`` call's arguments into the sessions it goes to.

    Args:
        arguments: The call's arguments: ``to`` is a thread key or a list of them,
            ``cc`` and ``bcc`` are lists of them.
        default: What ``to`` means when it is missing (a subagent's parent).

    Returns:
        The recipients, or None when any argument is malformed. A malformed call
        names nobody, so the tool refuses it and the gate never clears it.
    """
    to = arguments.get("to")
    if to is None:
        to = default
    names = _keys([to] if isinstance(to, str) else to)
    cc = _keys(arguments.get("cc"))
    bcc = _keys(arguments.get("bcc"))
    if not names or cc is None or bcc is None:
        return None
    to_keys = tuple(dict.fromkeys(names))
    cc_keys = tuple(t for t in dict.fromkeys(cc) if t not in to_keys)
    seen = (*to_keys, *cc_keys)
    bcc_keys = tuple(t for t in dict.fromkeys(bcc) if t not in seen)
    return Recipients(to_keys, cc_keys, bcc_keys)


def _keys(value: object) -> list[str] | None:
    """Return the value as a list of thread keys (none if missing), or None."""
    if value is None:
        return []
    if isinstance(value, list) and all(isinstance(t, str) and t for t in value):
        return list(value)
    return None
