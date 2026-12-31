"""What a closed approval card tells the model, as the text of a tool result.

The card's call is named with its trimmed arguments, so the model need not
remember which one it was. These texts reach the model only as the result of an
``approval_result`` call (``approval_tools``), never as a user message.
"""

from dataclasses import dataclass, replace

from chief.approval_answers import Approval
from chief.gate_text import call_text
from chief.provider.base import ToolCall


@dataclass(frozen=True)
class Outcome:
    """How a card closed.

    Attributes:
        verdict: One of approved, denied, expired, restarted, unsaved, withdrawn,
            scope changed.
        text: What the model is told.
        sent_at: When the approved call began to send the owner a text, in epoch
            seconds; None if it sent none.
    """

    verdict: str
    text: str
    sent_at: float | None = None


def _outcome(verdict: str, card_id: int, call: ToolCall, detail: str) -> Outcome:
    return Outcome(verdict, f"{verdict} #{card_id}: {call_text(call)} {detail}")


def pending_approved(
    card_id: int, call: ToolCall, result: str, sent_at: float | None = None
) -> Outcome:
    """Build the outcome of an approved call.

    Args:
        card_id: The card's number.
        call: The call that ran.
        result: What it returned, already screened.
        sent_at: When it began to send the owner a text, if it sent one.

    Returns:
        The outcome.
    """
    outcome = _outcome("approved", card_id, call, f"returned:\n{result}")
    return replace(outcome, sent_at=sent_at)


def pending_denied(card_id: int, call: ToolCall, reason: str) -> Outcome:
    """Build the outcome of a card that did not come back a yes.

    Args:
        card_id: The card's number.
        call: The call that was refused.
        reason: The owner's reason; may be empty.

    Returns:
        The outcome.
    """
    why = f": {reason}\n" if reason else ". "
    return _outcome(
        "denied",
        card_id,
        call,
        f"was denied by the owner{why}"
        "It did not run. Treat this as a no. Do not retry it on your own and do "
        "not reach the same effect another way (a shell equivalent, a different "
        "tool). Stop and tell the owner what you were about to do and why; if "
        "they then tell you to go ahead, you may.",
    )


def restarted(card_id: int, call: str, answer: str | None = None) -> Outcome:
    """Build the outcome of a card a restart cut short.

    Args:
        card_id: The card's number.
        call: The call, by tool name and arguments.
        answer: The owner's verdict if one was saved before the restart, else None.

    Returns:
        The outcome: a denial, an approval whose call's result is unknown,
        or a call that did not run.
    """
    if answer == Approval.DENY.value:
        return Outcome("restarted", f"denied #{card_id}: {call} did not run.")
    if answer is not None:
        return Outcome(
            "restarted",
            f"approved #{card_id}: {call}; its result is unknown: chief restarted "
            "before it was stored. It may have partly run, or finished. Check before "
            "asking again.",
        )
    return Outcome(
        "restarted",
        f"restarted #{card_id}: {call} did not run: chief restarted before the "
        "owner answered. It may be asked again if it is still wanted.",
    )


def unsaved(card_id: int, call: str) -> Outcome:
    """Build the outcome of an answer the ledger could not save.

    The call did not run: nothing runs before the answer is saved.

    Args:
        card_id: The card's number.
        call: The call, by tool name and arguments.

    Returns:
        The outcome.
    """
    return Outcome(
        "unsaved",
        f"unsaved #{card_id}: {call} did not run: the owner's answer could not be "
        "saved. It can be asked again.",
    )


def pending_expired(card_id: int, call: ToolCall) -> Outcome:
    """Build the outcome of a card nobody closed, held or not.

    Args:
        card_id: The card's number.
        call: The call that did not run.

    Returns:
        The outcome.
    """
    return _outcome(
        "expired", card_id, call, "did not run: no owner approval came within 48h."
    )


def pending_withdrawn(card_id: int, call: ToolCall) -> Outcome:
    """Build the outcome of a card chief took back itself.

    Args:
        card_id: The card's number.
        call: The call that did not run.

    Returns:
        The outcome.
    """
    return _outcome("withdrawn", card_id, call, "did not run: you withdrew it.")


def pending_reloaded(card_id: int, call: ToolCall) -> Outcome:
    """Build the outcome of a card a config reload overtook.

    Args:
        card_id: The card's number.
        call: The call that did not run.

    Returns:
        The outcome.
    """
    return _outcome(
        "reloaded",
        card_id,
        call,
        "did not run: the owner reloaded the config meanwhile, which changed or took "
        "away this tool. Ask again if it is still there and still wanted.",
    )


def scope_changed(card_id: int, call: ToolCall, pending: str) -> Outcome:
    """Build the outcome of an approved call whose scope moved under its card.

    Args:
        card_id: The number of the card that was approved.
        call: The call that did not run.
        pending: What the new card returned.

    Returns:
        The outcome.
    """
    return _outcome(
        "scope changed",
        card_id,
        call,
        f"did not run: what it applies to changed since that card. {pending}",
    )


def card_still_pending(card_id: int) -> str:
    """Build the answer for a card the owner has not closed.

    Args:
        card_id: The card's number.

    Returns:
        The text for the model.
    """
    return f"pending #{card_id}: the owner has not answered yet; the call has not run."
