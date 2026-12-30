"""Reminds a turn that is about to end without the answer its input is owed.

Some input is answered only by a tool: the owner's texts by ``text_owner``, their
group chat messages by ``group_chat``. The tool loop (:mod:`chief.agent.loop`) tells an
:class:`Owed` what the turn was given and which calls ran, and asks it what is still
unanswered when the turn would end.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from chief.gate_text import CARDED
from chief.provider.base import SENDER_KEY
from chief.provider.images import GROUP_EARLIER, GROUP_KEY, HOOK_KEY, INJECTED_KEY

GROUP_CHAT = "group_chat"
POSTED = "posted "  # how the group_chat tool's result starts for a new post
TALK = frozenset({"send_msg", GROUP_CHAT})  # calls that only talk, do no work


def reminder(text: str) -> dict[str, Any]:
    """Build the message a turn is reminded with.

    Args:
        text: What it says.
    """
    # Injected, so it joins the running turn instead of opening a new one.
    return {"role": "user", "content": text, INJECTED_KEY: True}


@dataclass(frozen=True, eq=False)
class Reply:
    """A tool that alone answers some input.

    Attributes:
        tool: The tool's name.
        sent: How the tool's result starts when the answer went out.
        reminder: The message for a turn that is about to end without one.
    """

    tool: str
    sent: str
    reminder: dict[str, Any]


GROUP_REPLY = Reply(
    tool=GROUP_CHAT,
    sent=POSTED,
    reminder=reminder(
        "Your answer to the owner's group chat message was not sent. Call the "
        f"{GROUP_CHAT} tool now with your answer. Writing [{GROUP_CHAT}] as text sends "
        "nothing."
    ),
)


class Owed:
    """The answers one turn still owes, each reminded of once."""

    def __init__(self, own: Reply | None) -> None:
        """Start owing nothing.

        Args:
            own: What answers the session's own chat; None when the turn's text does.
        """
        self._own = own
        self._open: dict[Reply, bool] = {}  # to whether it was reminded of

    def took(self, messages: Sequence[dict[str, Any]]) -> None:
        """Owe an answer, and a reminder, for a batch of new input.

        Args:
            messages: What the turn starts with, or the messages that joined it.
        """
        for message in messages:
            if (reply := self._answer_to(message)) is not None:
                self._open[reply] = False

    def _answer_to(self, message: dict[str, Any]) -> Reply | None:
        kind = message.get(GROUP_KEY)
        if message.get(HOOK_KEY) or kind == GROUP_EARLIER:
            return None
        # A session's post is owed no answer there, but its news may be the owner's.
        from_owner = message.get(SENDER_KEY) == "owner"  # adapters.base.OWNER
        return GROUP_REPLY if kind and from_owner else self._own

    def ran(self, tool: str, result: str) -> None:
        """Count a finished call, which may have been an owed answer.

        One a card stopped counts too: made again, it would raise a second card.

        Args:
            tool: The tool's name.
            result: What it returned.
        """
        for reply in list(self._open):
            if tool == reply.tool and result.startswith((reply.sent, *CARDED)):
                del self._open[reply]

    def due(self) -> list[Reply]:
        """List the answers still owed that no reminder was sent for."""
        return [reply for reply, reminded in self._open.items() if not reminded]

    def remind(self) -> list[dict[str, Any]]:
        """Take the reminders that are due; each comes once per batch of input."""
        due = self.due()
        self._open.update(dict.fromkeys(due, True))
        return [reply.reminder for reply in due]
