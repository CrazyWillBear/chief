"""The strings the gate emits.

These are the announce line and card to the owner, and the pending, result and
denial texts back to the model; ``gate.py`` decides and enforces.

The old denial ("denied by the gate") said only that something refused, which
reliably produced the wrong next move — denied ``write_file``, the model
reaches for a ``shell`` heredoc and gets the same effect anyway. So both texts
name the workarounds and forbid them.

They are two texts rather than one because the right next move differs. A card
decline is a decision the owner can revisit, so it may be retried once they
say so; a never-list entry can only be changed by the owner editing config, so
the model must not go looking for another route — including editing that
config itself, which the self-edit skill otherwise teaches it to do.
"""

import json
from collections.abc import Sequence

from chief.provider.base import ToolCall

# Arguments are rendered into the announcement line; a shell heredoc or a
# whole file body would otherwise flood the owner's channel.
ANNOUNCE_ARG_LIMIT = 160

# Marks the gate's own refusal in an announce line.
DENIED_SUFFIX = " — denied by the gate"

ONCE_ONLY_NOTE = 'owner-only: "always" (❤️) counts as once and saves no rule'
NO_SCOPE_NOTE = '"always" counts as once: the scope hook gave no value'

# A card's answers, each as (word to type, note shown after its number).
YES = ("yes", "")
ALWAYS = ("always", "")
NO = ("no", "")


def numbered_answers(card_id: int | None, choices: Sequence[tuple[str, str]]) -> str:
    """List a card's answers in the typed form that reaches it.

    Only ``<word> N`` answers a card (a bare "yes" runs a turn), so every card
    builds its answer list here.

    Args:
        card_id: The card's number; None leaves the words bare.
        choices: The answers on offer, each a word and a note about it.

    Returns:
        The answers, such as ``yes 3 / no 3``.
    """
    number = "" if card_id is None else f" {card_id}"
    return " / ".join(f"{word}{number}{note}" for word, note in choices)


def announce_text(
    call: ToolCall, *, denied: bool = False, by: str | None = None
) -> str:
    """Build the one-line "running this now" notice for a non-card tool call.

    Args:
        call: The tool call being announced.
        denied: Whether the call is being refused.
        by: The package whose pre_tool hook refused it; its refusal gets its own
            suffix.

    Returns:
        The notice, with the arguments truncated to ``ANNOUNCE_ARG_LIMIT``.
    """
    suffix = (f" — denied by {by}" if by else DENIED_SUFFIX) if denied else ""
    return f"⚙ {call_text(call)}{suffix}"


def call_text(call: ToolCall) -> str:
    """Name a call and its arguments on one line.

    Args:
        call: The tool call.

    Returns:
        ``name {args}``, the JSON arguments cut at ``ANNOUNCE_ARG_LIMIT``.
    """
    arguments = json.dumps(call.arguments, default=str)
    if len(arguments) > ANNOUNCE_ARG_LIMIT:
        arguments = arguments[:ANNOUNCE_ARG_LIMIT] + "…"
    return f"{call.name} {arguments}"


def pending_text(card_id: int) -> str:
    """Build the immediate result of a carded call.

    Args:
        card_id: The card's number.

    Returns:
        The text for the model.
    """
    return f"waiting for owner approval (#{card_id}); you'll be told the result."


def card_question(
    call: ToolCall,
    card_id: int | None = None,
    *,
    once_only: bool = False,
    saves: str | None = None,
    no_scope: bool = False,
) -> str:
    """Build the text of the gate's approval card.

    Args:
        call: The call awaiting approval.
        card_id: The card's number; None leaves it and the answers unnumbered.
        once_only: Whether the call is owner-only, so no answer saves a rule.
        saves: The rule "always" records; shown when narrower than the tool.
        no_scope: Whether the call is scoped by a hook that gave no value, so
            "always" records nothing.

    Returns:
        The question for the owner.
    """
    number = "" if card_id is None else f" (#{card_id})"
    if once_only:
        answers = f"{numbered_answers(card_id, (YES, NO))} ({ONCE_ONLY_NOTE})"
    elif no_scope:
        answers = f"{numbered_answers(card_id, (YES, NO))} ({NO_SCOPE_NOTE})"
    else:
        narrower = saves is not None and saves != call.name
        always = ("always", f" (saves {saves!r})") if narrower else ALWAYS
        answers = numbered_answers(card_id, (YES, always, NO))
    return f"approve tool call {call.name}({call.arguments}){number}? {answers}"


def network_card_question(
    call: ToolCall,
    cwd: str,
    card_id: int | None = None,
    *,
    saves: tuple[str, ...] = (),
) -> str:
    """Build the text of the card asking to give a shell command the network.

    Args:
        call: The shell call awaiting approval.
        cwd: The directory it would run in.
        card_id: The card's number; None leaves it and the answers unnumbered.
        saves: The rules "always" records; none leaves it off the answers.

    Returns:
        The question for the owner.
    """
    command = call.arguments.get("command", "")
    number = "" if card_id is None else f" (#{card_id})"
    rules = ", ".join(repr(rule) for rule in saves)
    always = [("always", f" (saves {rules})")] if saves else []
    return (
        f"approve network access for shell command {command!r} in {cwd}{number}? "
        f"{numbered_answers(card_id, [YES, *always, NO])}"
    )


def scope_changed(card_id: int, tool_name: str, pending: str) -> str:
    """Build the message for an approved call whose scope moved under its card.

    Args:
        card_id: The number of the card that was approved.
        tool_name: The tool that did not run.
        pending: What the new card returned.

    Returns:
        The message for the model.
    """
    return (
        f"[approval #{card_id}] {tool_name!r} did not run: what it applies to "
        f"changed since that card. {pending}"
    )


def card_denied(tool_name: str) -> str:
    """Build the denial for a blocking card that did not come back a yes.

    Args:
        tool_name: The tool that was refused.

    Returns:
        The error text for the model.
    """
    # ``Approval.DENY`` also covers the timeout and an unparseable answer, so
    # this must not claim the owner typed "no", only that no approval arrived.
    return (
        f"error: the owner did not approve tool {tool_name!r} — they declined, "
        "or the card went unanswered. Treat this as a no. Do not retry it on "
        "your own and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop and tell the owner what you were "
        "about to do and why; if they then tell you to go ahead, you may."
    )


def pending_approved(card_id: int, tool_name: str, result: str) -> str:
    """Build the message delivering an approved call's result.

    Args:
        card_id: The card's number.
        tool_name: The tool that ran.
        result: What it returned.

    Returns:
        The message for the model.
    """
    return (
        f"[approval #{card_id}] the owner approved {tool_name!r}; it ran with the "
        f"original arguments and returned:\n{result}"
    )


def pending_denied(card_id: int, tool_name: str, reason: str) -> str:
    """Build the message for a card that did not come back a yes.

    Args:
        card_id: The card's number.
        tool_name: The tool that was refused.
        reason: The owner's reason; may be empty.

    Returns:
        The message for the model.
    """
    why = f": {reason}\n" if reason else ". "
    return (
        f"[approval #{card_id}] {tool_name!r} was denied by the owner{why}"
        "It did not run. Treat this as a no. Do not retry it on your own and do "
        "not reach the same effect another way (a shell equivalent, a different "
        "tool). Stop and tell the owner what you were about to do and why; if "
        "they then tell you to go ahead, you may."
    )


def pending_expired(card_id: int, tool_name: str) -> str:
    """Build the message for a card the owner never answered.

    Args:
        card_id: The card's number.
        tool_name: The tool that did not run.

    Returns:
        The message for the model.
    """
    return (
        f"[approval #{card_id}] {tool_name!r} expired: the owner did not answer "
        "within 48h, so it did not run."
    )


def never_denied(tool_name: str) -> str:
    """Build the denial for a tool on the gate's never list.

    Args:
        tool_name: The tool that was refused.

    Returns:
        The error text for the model.
    """
    return (
        f"error: tool {tool_name!r} is on the gate's never list. No approval "
        "card can lift that — only the owner can, by changing `gate.never` in "
        "config.yaml. Do not retry it, do not edit that config yourself to "
        "lift it, and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop this line of work and tell the "
        "owner what you needed it for."
    )


def hook_denied(tool_name: str, package: str) -> str:
    """Build the denial for a call a package's pre_tool hook refused.

    Args:
        tool_name: The tool that was refused.
        package: The package that refused it.

    Returns:
        The error text for the model.
    """
    # The same shape as a card decline: the owner can overrule it by saying so,
    # so the model is told to stop and ask, not to route around it.
    return (
        f"error: the {package} package refused tool {tool_name!r} on the owner's "
        "behalf. Treat this as a no. Do not retry it on your own and do not reach "
        "the same effect another way (a shell equivalent, a different tool). Stop "
        "and tell the owner what you were about to do and why; if they then tell "
        "you to go ahead, you may try again."
    )
