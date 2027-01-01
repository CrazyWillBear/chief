"""The owner's approval cards for squads' and proxies' risky steps.

Each builder takes the card's number last, so ``functools.partial`` makes it the
builder the approval broker calls. Names an agent chose are ``json.dumps``-ed in
the card text, so a name cannot forge an answer line.
"""

import json
from collections.abc import Mapping, Sequence

from chief.card_frame import CallQuestion
from chief.gate_text import NO, YES, numbered_answers
from chief.persistence.squads import Squad
from chief.squads.text import SHARES_INSTRUCTIONS, short_name, short_names

KEEPS_CARDS_NOTE = (
    "You turned auto mode off in that chat, or its setting could not be read. In "
    "the squad it follows the squad's setting instead, until it leaves."
)
# Each card that deletes a squad says its Instructions.md goes with it.
_INSTRUCTIONS_GO = "The squad's Instructions.md is deleted with it."


def add_question(
    squad: Squad,
    session: str,
    limit: int,
    message: str,
    model: str | None,
    effort: str | None,
    temporary: bool,
    card_id: int,
) -> str:
    """The card for adding a session to a squad that is at its member limit.

    Args:
        squad: The squad that is full.
        session: The session the agent wants to add.
        limit: The squad's member limit.
        message: The first message the session is sent, if the call gives one.
        model: The model the session is made with; None for chief's default.
        effort: The effort the session is made with; None for the default.
        temporary: Whether the session leaves the squad once its job is done.
        card_id: The card's number.
    """
    given = {
        "model": model or "",
        "effort": effort or "",
        "temporary": "yes" if temporary else "",
        "message": message,
    }
    shown = {key: value for key, value in given.items() if value}
    return _card(
        f"approve adding {json.dumps(session)} to squad {json.dumps(squad.name)}, "
        f"which is at its limit of {limit} members (#{card_id})?{_details(shown)}",
        card_id,
        title="Add a member past the limit?",
        args={"name": squad.name, "session": session, **shown},
        note=f"Members now: {short_names(squad.members)}. Limit: {limit}.",
    )


def keeps_cards_question(squad: Squad, thread_key: str, card_id: int) -> str:
    """The card for adding a chat the owner took out of auto mode.

    Args:
        squad: The squad it would join.
        thread_key: The chat.
        card_id: The card's number.
    """
    note = KEEPS_CARDS_NOTE
    return _card(
        f"approve adding {json.dumps(short_name(thread_key))} to squad "
        f"{json.dumps(squad.name)} (#{card_id})? {note}",
        card_id,
        title="Add a chat you took out of auto mode?",
        args={"name": squad.name, "session": short_name(thread_key)},
        note=note,
    )


def wider_note(squad: Squad, wider: Sequence[str]) -> str:
    """Say what a chat has past a squad's starting permission groups.

    Args:
        squad: The squad it would join.
        wider: Each such thing, in words.
    """
    return (
        "It has more than the squad's permission groups for new members "
        f"({', '.join(squad.permission_groups)}) cover: {', '.join(wider)}. In the "
        "squad it keeps all of that."
    )


def wider_question(
    squad: Squad, thread_key: str, wider: Sequence[str], card_id: int
) -> str:
    """The card for adding a chat that has more than the squad's groups cover.

    Args:
        squad: The squad it would join.
        thread_key: The chat.
        wider: What it has past them, in words.
        card_id: The card's number.
    """
    note = wider_note(squad, wider)
    return _card(
        f"approve adding {json.dumps(short_name(thread_key))} to squad "
        f"{json.dumps(squad.name)} (#{card_id})? {note}",
        card_id,
        title="Add a chat with more than the squad's groups?",
        args={"name": squad.name, "session": short_name(thread_key)},
        note=note,
    )


def outside_note(squad: Squad, shares_instructions: bool) -> str:
    """Say what a chat with other people in it means for a squad it joins.

    Args:
        squad: The squad it would join.
        shares_instructions: Whether the squad has an Instructions.md to share.
    """
    note = (
        f"Other people are in that chat, and the messages of "
        f"{short_name(squad.leader)}, the squad's leader, will direct it."
    )
    return f"{note} Also, {SHARES_INSTRUCTIONS}." if shares_instructions else note


def outside_question(
    squad: Squad, thread_key: str, message: str, shares_instructions: bool, card_id: int
) -> str:
    """The card for adding a chat that has someone other than the owner in it.

    Args:
        squad: The squad it would join.
        thread_key: The chat.
        message: The first message it is sent, if the call gives one.
        shares_instructions: Whether the squad has an Instructions.md to share.
        card_id: The card's number.
    """
    note = outside_note(squad, shares_instructions)
    shown = {"message": message} if message else {}
    return _card(
        f"approve adding {json.dumps(short_name(thread_key))} to squad "
        f"{json.dumps(squad.name)} (#{card_id})? {note}{_details(shown)}",
        card_id,
        title="Add a chat with other people?",
        args={"name": squad.name, "session": short_name(thread_key), **shown},
        note=note,
    )


def _details(shown: Mapping[str, str]) -> str:
    """Show each value of a call on a line of its own."""
    # json.dumps keeps each value on one line, so a message cannot forge an answer.
    return "".join(f"\n{key}: {json.dumps(value)}" for key, value in shown.items())


def remove_question(squad: Squad, key: str, card_id: int) -> str:
    """The card for taking a squad's last member out, which deletes the squad.

    Args:
        squad: The squad whose last member would go.
        key: That member's thread key.
        card_id: The card's number.
    """
    return _card(
        f"approve removing {json.dumps(short_name(key))} from squad "
        f"{json.dumps(squad.name)}, its last member (#{card_id})? "
        f"The squad is deleted with it. {_INSTRUCTIONS_GO}",
        card_id,
        title="Remove the last member?",
        args={"name": squad.name, "session": short_name(key)},
        note=f"The session stays. {_INSTRUCTIONS_GO}",
    )


def remove_at_limit_question(squad: Squad, key: str, card_id: int) -> str:
    """The card for taking a member out of a squad that is at its spend limit.

    Args:
        squad: The squad at its limit.
        key: The member's thread key.
        card_id: The card's number.
    """
    return _card(
        f"approve removing {json.dumps(short_name(key))} from squad "
        f"{json.dumps(squad.name)}, which is at its spend limit (#{card_id})? "
        "Its calls would no longer count toward the limit or stop with the squad.",
        card_id,
        title="Remove a member at the limit?",
        args={"name": squad.name, "session": short_name(key)},
        note="The session stays.",
    )


def delete_question(squad: Squad, card_id: int) -> str:
    """The card for deleting a squad; its sessions stay unless approved apart.

    Args:
        squad: The squad to delete.
        card_id: The card's number.
    """
    return _card(
        f"approve deleting squad {json.dumps(squad.name)} (#{card_id})? "
        f"{_INSTRUCTIONS_GO}",
        card_id,
        title="Delete this squad?",
        args={"name": squad.name},
        note=(
            f"Leader: {short_names([squad.leader])}. "
            f"Members: {short_names(squad.members)}. The sessions stay. "
            f"{_INSTRUCTIONS_GO}"
        ),
    )


def sessions_question(
    squad: Squad, sessions: Sequence[str], ending: str, card_id: int
) -> str:
    """The card for deleting the sessions that were made for a squad.

    Args:
        squad: The squad being deleted.
        sessions: The made sessions that would be deleted.
        ending: The schedules those deletes would end, or "" for none.
        card_id: The card's number.
    """
    question = (
        f"also delete these sessions made for squad {json.dumps(squad.name)} "
        f"(#{card_id})? {json.dumps(list(sessions))}"
    )
    note = "Answer no to keep them."
    if ending:  # the web card shows the note, the phone the question
        question += f"\n{ending}"
        note = f"{ending}\nAnswer no to keep the sessions and their schedules."
    return _card(
        question,
        card_id,
        title="Delete the sessions made for the squad?",
        args={"name": squad.name},
        note=note,
    )


def proxy_question(thread_key: str, proxy: str | None, card_id: int) -> str:
    """The card for changing who speaks to the owner for a session.

    Args:
        thread_key: The session.
        proxy: Its new proxy; None makes it speak to the owner itself.
        card_id: The card's number.
    """
    session = short_name(thread_key)
    name = "off" if proxy is None else short_name(proxy)
    if proxy is None:
        change = f"having {json.dumps(session)} reach you in its own chat"
        note = "You read and answer it there from now on."
    else:
        change = f"having {json.dumps(session)} reach you through {json.dumps(name)}"
        note = (
            "Its news and approval cards show in that chat, and what that chat "
            "tells it counts as an instruction."
        )
    return _card(
        f"approve {change} (#{card_id})? {note}",
        card_id,
        title="Change how this session reaches you?",
        args={"session": session, "proxy": name},
        note=note,
        tool="session",
    )


def _card(
    text: str,
    card_id: int,
    *,
    title: str,
    args: dict[str, str],
    note: str,
    tool: str = "squad",
) -> CallQuestion:
    return CallQuestion(
        f"{text}\n{numbered_answers(card_id, (YES, NO))}",
        tool=tool,
        title=title,
        args=args,
        note=note,
    )
