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
        parts: The frame fields: ``tool``, ``title``, ``args``, ``note``,
            ``always`` and, when set, ``to`` and ``here_only``.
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
        here_only: bool = False,
        to: str = "",
    ) -> Self:
        """Attach the card's parts to its text.

        Args:
            text: The question, as every other surface shows it.
            tool: The tool's exact name.
            title: What the web card asks.
            args: What would run, by argument name.
            note: Anything else the owner should know.
            always: Whether "always" is on offer.
            here_only: Whether it is offered for the asking chat alone.
            to: The chat a ``reply`` goes to, which the page names.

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
        if here_only:
            question.parts["here_only"] = True
        if to:
            question.parts["to"] = to
        return question


def _dump(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def tagged(question: str, name: str) -> str:
    """Name the session a question is from.

    Args:
        question: The question, with or without web parts.
        name: What to call the session, such as ``member a``.

    Returns:
        The question with the name in its text and in its web title.
    """
    name = " ".join(name.split())
    text = f"{name}: {question}"
    if not isinstance(question, CallQuestion):
        return text
    title = f"{name[:1].upper()}{name[1:]}: {question.parts['title']}"
    # An "always" from here saves to the member's chat, not the one shown.
    return _reworded(question, text, title=title, here_in=name)


def noted(question: str, note: str) -> str:
    """Add what a squad's leader says about a member's call to its question.

    Args:
        question: The question, with or without web parts.
        note: The leader's words; blank adds nothing.

    Returns:
        The question with the note last in its text and in its web note.
    """
    note = " ".join(note.split())
    if not note:
        return question
    # Last in the text: /approvals lists a card by its first line, the call.
    line = f"leader's note: {note}"
    text = f"{question}\n{line}"
    if not isinstance(question, CallQuestion):
        return text
    earlier = question.parts["note"]
    return _reworded(question, text, note=f"{earlier}\n{line}" if earlier else line)


def _reworded(question: CallQuestion, text: str, **parts: str) -> CallQuestion:
    """Copy a question with new text and parts; the call's own stay as they are."""
    # Not through the constructor: the parts already hold the arguments as text.
    copy = str.__new__(CallQuestion, text)
    copy.parts = question.parts | parts
    return copy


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
    if card.subagent:
        frame["subagent"] = {"id": card.subagent, "name": card.subagent_name}
    if isinstance(card.shown_as, CallQuestion):
        frame |= card.shown_as.parts
    return frame
