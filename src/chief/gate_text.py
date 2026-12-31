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
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from chief.card_frame import CallQuestion
from chief.provider.base import ToolCall

# Arguments are rendered into the announcement line; a shell heredoc or a
# whole file body would otherwise flood the owner's channel.
ANNOUNCE_ARG_LIMIT = 160

# Marks the gate's own refusal in an announce line.
DENIED_SUFFIX = " — denied by the gate"

ONCE_ONLY_NOTE = 'owner-only: "always" (❤️) counts as once and saves no rule'
NO_SCOPE_NOTE = '"always" counts as once: the scope hook gave no value'
UNNAMED_COPY_NOTE = (
    '"always" counts as once: the rule it saves names only "to", '
    "and this send has a copy"
)
# The web card has no Always button for these, so it says only what it can do.
ONCE_WEB_NOTE = "This can only be allowed once at a time."
# On a card that can save a rule, the phone (which shows only the text) is told
# what a ❤️ tapback means, since it counts as the typed "always" (only in the chat
# that asked).
TAPBACK_NOTE = "❤️ is “always”: only in the chat that asked"
# Said on a card a subagent asked for: "always" then saves to its parent chat.
SUBAGENT_WHERE = " from a subagent of this chat"


# Said on every call of a chat whose settings file cannot be used.
def unusable_text(reason: str) -> str:
    """Say why every call in the chat asks until its settings are fixed."""
    return (
        f"This chat's settings can't be used ({reason}), "
        "so every call asks until they are fixed."
    )


# Said when "always" could not save its rule: the call ran, but only this once.
RULE_UNSAVED = (
    "The rule was not saved, so this allowed the call once only. Tell the owner.\n"
)

# How the result of a call starts when a card stopped it: it waits on the owner, is
# held for a squad's leader, or was not approved. Made again, it raises another card.
WAITING = "waiting for owner approval (#"
HELD = "held (#"
NOT_APPROVED = "error: the owner did not approve tool "
CARDED = (WAITING, HELD, NOT_APPROVED)

# A card's answers, each as (word to type, note shown after its number). "always"
# saves this chat's rule; "always everywhere" saves the config's (it is typed only).
YES = ("yes", "")
HERE = ("always", " (only in the chat that asked)")
EVERYWHERE = ("always everywhere", "")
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


def call_text(call: ToolCall, limit: int = ANNOUNCE_ARG_LIMIT) -> str:
    """Name a call and its arguments on one line.

    Args:
        call: The tool call.
        limit: How many characters of arguments to show.

    Returns:
        ``name {args}``, the JSON arguments cut at ``limit``.
    """
    arguments = json.dumps(call.arguments, default=str)
    if len(arguments) > limit:
        arguments = arguments[:limit] + "…"
    return f"{call.name} {arguments}"


def leader_call_text(call: ToolCall, limit: int = ANNOUNCE_ARG_LIMIT) -> str:
    """Name a call for a member's leader: its blind copies are counted, not named.

    Args:
        call: The tool call.
        limit: How many characters of arguments to show.

    Returns:
        :func:`call_text`, with the ``bcc`` names left out and "and blind copies"
        after them when there are any.
    """
    if not call.arguments.get("bcc"):
        return call_text(call, limit)
    shown = {name: value for name, value in call.arguments.items() if name != "bcc"}
    return f"{call_text(replace(call, arguments=shown), limit)} and blind copies"


def pending_text(card_id: int, reason: str = "") -> str:
    """Build the immediate result of a carded call.

    Args:
        card_id: The card's number.
        reason: Why a hook asked for the card, if it said.

    Returns:
        The text for the model.
    """
    why = f" because of: {reason}" if reason else ""
    return f"{WAITING}{card_id}){why}; you'll be told the result."


def _with_reason(text: str, note: str, reason: str) -> tuple[str, str]:
    """Add a hook's reason to a card's text and to its web note."""
    if not reason:
        return text, note
    # Last in the text: /approvals lists a card by its first line, the call.
    why = f"why: {reason}"
    return f"{text}\n{why}", f"{why}\n{note}" if note else why


def _title(tool: str) -> str:
    if tool == "shell":
        return "Run this command?"
    plain = tool.removeprefix("mcp_").replace("_", " ").strip()
    return f"Allow \u201c{plain}\u201d?"


def _covering(here_only: bool) -> str:
    """Start the note saying what an "always" answer will cover."""
    return "Always here will cover" if here_only else "Either always answer will cover"


def card_question(
    call: ToolCall,
    card_id: int | None = None,
    *,
    once_only: bool = False,
    saves: str | None = None,
    covers: str | None = None,
    no_scope: bool = False,
    unnamed_copy: bool = False,
    reason: str = "",
    subagent: bool = False,
    to: str = "",
    here_only: bool = False,
) -> CallQuestion:
    """Build the text of the gate's approval card.

    Args:
        call: The call awaiting approval.
        card_id: The card's number; None leaves it and the answers unnumbered.
        once_only: Whether the call is owner-only, so no answer saves a rule.
        saves: The rule "always" records; shown when narrower than the tool.
        covers: What "always" covers, in words; shown instead of the rule.
        no_scope: Whether the call is scoped by a hook that gave no value, so
            "always" records nothing.
        unnamed_copy: Whether a send's scoped rule would leave out its copies,
            so "always" records nothing.
        reason: Why a hook asked for the card, if it said.
        subagent: Whether a subagent of this chat made the call.
        to: The chat the call answers in, when the call names none (``reply``).
        here_only: Whether "always" is offered for the asking chat alone.

    Returns:
        The question for the owner.
    """
    recipient = f" to {to}" if to else ""
    number = "" if card_id is None else f" (#{card_id})"
    where = SUBAGENT_WHERE if subagent else ""
    note = ""
    if once_only or no_scope:
        reason_text = ONCE_ONLY_NOTE
        if not once_only:
            reason_text = UNNAMED_COPY_NOTE if unnamed_copy else NO_SCOPE_NOTE
        answers = f"{numbered_answers(card_id, (YES, NO))} ({reason_text})"
        note = ONCE_WEB_NOTE
    else:
        narrower = saves is not None and saves != call.name
        here = HERE
        everywhere = EVERYWHERE
        if narrower and covers:
            here = ("always", f" (only in the chat that asked; {covers})")
            everywhere = ("always everywhere", f" ({covers})")
            note = f"{_covering(here_only)} {covers}."
        elif narrower:
            here = ("always", f" (only in the chat that asked; saves {saves!r})")
            everywhere = ("always everywhere", f" (saves {saves!r})")
            note = f"{_covering(here_only)} {saves!r}."
        else:
            here, everywhere, note = HERE, EVERYWHERE, ""
        offered = (here,) if here_only else (here, everywhere)
        answers = numbered_answers(card_id, (YES, *offered, NO))
        answers = f"{answers} ({TAPBACK_NOTE})"
    text, note = _with_reason(
        f"approve tool call {call.name}({call.arguments}){recipient}{number}{where}? "
        f"{answers}",
        note,
        reason,
    )
    return CallQuestion(
        text,
        tool=call.name,
        title=_title(call.name),
        args=call.arguments,
        note=note,
        always=not (once_only or no_scope),
        here_only=here_only,
        to=to,
    )


def outside_text(target: Path) -> str:
    """Say why a write outside a chat's own folders is carded.

    Args:
        target: The file it writes.
    """
    does = "changes" if os.path.exists(target) else "creates"
    return (
        f"This {does} a file outside this chat's own folder, and other people write "
        "in this chat."
    )


def folder_words(folder: Path) -> str:
    """Say what "always" covers on the card of such a write.

    Args:
        folder: The folder the file is in.
    """
    return f"files right in {folder}, not in its subfolders"


#: What a command that needs the network gets in a chat that may have none.
NO_INTERNET = (
    "error: this chat's terminal may not use the internet, and no approval is asked "
    "for: its permissions say no, or its settings can't be read. Do not retry it, and "
    "do not reach the internet another way: tell the owner what you needed it for."
)


def network_card_question(
    call: ToolCall,
    cwd: str,
    card_id: int | None = None,
    *,
    apps: bool = False,
    saves: tuple[str, ...] = (),
    reason: str = "",
    subagent: bool = False,
    here_only: bool = False,
) -> str:
    """Build the text of the card asking to give a shell command the network.

    Args:
        call: The shell call awaiting approval.
        cwd: The directory it would run in.
        card_id: The card's number; None leaves it and the answers unnumbered.
        apps: Whether the command wants to make another app act; the grant lets it.
        saves: The rules "always" records; none leaves it off the answers.
        reason: Why a hook asked for the card, if it said.
        subagent: Whether a subagent of this chat made the call.
        here_only: Whether "always" is offered for the asking chat alone.

    Returns:
        The question for the owner.
    """
    wants = "control of other apps, with network access," if apps else "network access"
    command = call.arguments.get("command", "")
    number = "" if card_id is None else f" (#{card_id})"
    where = SUBAGENT_WHERE if subagent else ""
    rules = ", ".join(repr(rule) for rule in saves)
    always = (
        [
            ("always", f" (only in the chat that asked; saves {rules})"),
            *(() if here_only else (EVERYWHERE,)),
        ]
        if saves
        else []
    )
    answers = numbered_answers(card_id, [YES, *always, NO])
    if saves:
        answers = f"{answers} ({TAPBACK_NOTE})"
    text, note = _with_reason(
        f"approve {wants} for shell command {command!r} in {cwd}"
        f"{number}{where}? "
        f"{answers}",
        f"{_covering(here_only)} {rules}." if saves else "",
        reason,
    )
    return CallQuestion(
        text,
        tool=call.name,
        title="Allow control of other apps?" if apps else "Allow network access?",
        args={"command": command, "folder": cwd},
        note=note,
        always=bool(saves),
        here_only=here_only,
    )


def card_denied(tool_name: str, reason: str = "") -> str:
    """Build the denial for a blocking card that did not come back a yes.

    Args:
        tool_name: The tool that was refused.
        reason: Why a hook asked for the card, if it said.

    Returns:
        The error text for the model.
    """
    # ``Approval.DENY`` also covers the timeout and an unparseable answer, so
    # this must not claim the owner typed "no", only that no approval arrived.
    why = f"It was carded because of: {reason}. " if reason else ""
    return (
        f"{NOT_APPROVED}{tool_name!r} — they declined, "
        f"or the card went unanswered. {why}Treat this as a no. Do not retry it on "
        "your own and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop and tell the owner what you were "
        "about to do and why; if they then tell you to go ahead, you may."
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


def hook_denied(tool_name: str, package: str, reason: str = "") -> str:
    """Build the denial for a call a package's pre_tool hook refused.

    Args:
        tool_name: The tool that was refused.
        package: The package that refused it.
        reason: Why it refused, if it said.

    Returns:
        The error text for the model.
    """
    # The same shape as a card decline: the owner can overrule it by saying so,
    # so the model is told to stop and ask, not to route around it.
    why = f" because of: {reason}" if reason else ""
    return (
        f"error: the {package} package refused tool {tool_name!r} on the owner's "
        f"behalf{why}. Treat this as a no. Do not retry it on your own and do not "
        "reach the same effect another way (a shell equivalent, a different tool). "
        "Stop and tell the owner what you were about to do and why; if they then tell "
        "you to go ahead, you may try again."
    )
