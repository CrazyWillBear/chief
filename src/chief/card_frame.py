"""What the web UI gets of an approval card: its text, and the card's parts.

Every other surface shows only the text. The web card lays the parts out, so they
travel beside it as strings and are never picked back out of it: the text holds
what is being approved, which could pose as the card's own wording.
"""

import json
from collections.abc import Mapping
from typing import Any, Self

from chief.approvals import Card


class CallQuestion(str):
    """A card's text that also keeps the parts the web card shows.

    Attributes:
        parts: The frame fields: ``tool``, ``title``, ``args``, ``note`` and
            ``always``.
    """

    parts: dict[str, object]

    def __new__(
        cls,
        text: str,
        *,
        tool: str,
        title: str,
        args: Mapping[str, Any],
        note: str = "",
        always: bool = False,
    ) -> Self:
        """Attach the card's parts to its text.

        Args:
            text: The question, as every other surface shows it.
            tool: The tool's exact name.
            title: What the web card asks.
            args: What would run, by argument name.
            note: Anything else the owner should know.
            always: Whether "always" is on offer.

        Returns:
            The question.
        """
        question = super().__new__(cls, text)
        # Text here, so the browser never rounds a number or rejects a NaN.
        shown = [
            (name, value if isinstance(value, str) else _dump(value))
            for name, value in args.items()
        ]
        question.parts = {
            "tool": tool,
            "title": title,
            "args": shown,
            "note": note,
            "always": always,
        }
        return question


def _dump(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def tagged(question: str, member: str) -> str:
    """Name the squad member a question is from.

    Args:
        question: The question, with or without web parts.
        member: The member's name.

    Returns:
        The question with the name in its text and in its web title.
    """
    name = " ".join(member.split())
    text = f"member {name}: {question}"
    if not isinstance(question, CallQuestion):
        return text
    # Not through the constructor: the parts already hold the arguments as text.
    tagged_question = str.__new__(CallQuestion, text)
    title = f"Member {name}: {question.parts['title']}"
    tagged_question.parts = question.parts | {"title": title}
    return tagged_question


def card_frame(card: Card) -> dict[str, object]:
    """Build the frame that shows an open card in the web UI.

    Args:
        card: The open card.

    Returns:
        The ``approval`` frame, with the card's parts when it has them.
    """
    frame: dict[str, object] = {
        "type": "approval",
        "thread": card.shown_in,
        "id": card.id,
        "question": card.shown_as,
    }
    if isinstance(card.shown_as, CallQuestion):
        frame |= card.shown_as.parts
    return frame
