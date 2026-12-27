"""The owner's approval cards for the squad tool's risky steps.

Each builder takes the card's number last, so ``functools.partial`` makes it the
builder the approval broker calls. Names an agent chose are ``json.dumps``-ed in
the card text, so a name cannot forge an answer line.
"""

import json
from collections.abc import Sequence

from chief.card_frame import CallQuestion
from chief.gate_text import NO, YES, numbered_answers
from chief.persistence.squads import Squad
from chief.squads.text import short_name, short_names


def add_question(
    squad: Squad,
    session: str,
    limit: int,
    message: str,
    model: str | None,
    effort: str | None,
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
        card_id: The card's number.
    """
    given = {"model": model or "", "effort": effort or "", "message": message}
    shown = {key: value for key, value in given.items() if value}
    # json.dumps keeps each value on one line, so a message cannot forge an answer.
    details = "".join(f"\n{key}: {json.dumps(value)}" for key, value in shown.items())
    return _card(
        f"approve adding {json.dumps(session)} to squad {json.dumps(squad.name)}, "
        f"which is at its limit of {limit} members (#{card_id})?{details}",
        card_id,
        title="Add a member past the limit?",
        args={"name": squad.name, "session": session, **shown},
        note=f"Members now: {short_names(squad.members)}. Limit: {limit}.",
    )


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
        "The squad is deleted with it.",
        card_id,
        title="Remove the last member?",
        args={"name": squad.name, "session": short_name(key)},
        note="The session stays.",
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
        f"approve deleting squad {json.dumps(squad.name)} (#{card_id})?",
        card_id,
        title="Delete this squad?",
        args={"name": squad.name},
        note=(
            f"Leader: {short_names([squad.leader])}. "
            f"Members: {short_names(squad.members)}. The sessions stay."
        ),
    )


def sessions_question(squad: Squad, sessions: Sequence[str], card_id: int) -> str:
    """The card for deleting the sessions that were made for a squad.

    Args:
        squad: The squad being deleted.
        sessions: The made sessions that would be deleted.
        card_id: The card's number.
    """
    return _card(
        f"also delete these sessions made for squad {json.dumps(squad.name)} "
        f"(#{card_id})? {json.dumps(list(sessions))}",
        card_id,
        title="Delete the sessions made for the squad?",
        args={"name": squad.name},
        note="Answer no to keep them.",
    )


def _card(
    text: str,
    card_id: int,
    *,
    title: str,
    args: dict[str, str],
    note: str,
) -> CallQuestion:
    return CallQuestion(
        f"{text}\n{numbered_answers(card_id, (YES, NO))}",
        tool="squad",
        title=title,
        args=args,
        note=note,
    )
