"""What the web UI gets of an approval card: its text, and the call it is about.

Every other surface shows only the text. The web card lays the call's own
arguments out, so they travel beside it instead of being picked back out of it.
"""

from typing import Any, Self

from chief.approvals import Card


class CallQuestion(str):
    """A card's text that also keeps the call it asks about, for the web card.

    Attributes:
        tool: The tool's exact name.
        args: What it would run with.
    """

    tool: str
    args: dict[str, Any]

    def __new__(cls, text: str, tool: str, args: dict[str, Any]) -> Self:
        """Attach the call to the text.

        Args:
            text: The question, as every other surface shows it.
            tool: The tool's exact name.
            args: What it would run with.

        Returns:
            The question.
        """
        question = super().__new__(cls, text)
        question.tool, question.args = tool, args
        return question


def card_frame(card: Card) -> dict[str, object]:
    """Build the frame that shows an open card in the web UI.

    Args:
        card: The open card.

    Returns:
        The ``approval`` frame; it carries the call when the card is about one.
    """
    frame: dict[str, object] = {
        "type": "approval",
        "thread": card.thread_key,
        "id": card.id,
        "question": card.question,
    }
    if isinstance(card.question, CallQuestion):
        frame |= {"tool": card.question.tool, "args": card.question.args}
    return frame
