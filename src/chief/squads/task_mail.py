"""The mail a task board change causes, as rows to store with the change."""

from collections.abc import Mapping

from chief.adapters.base import PEER, SYSTEM
from chief.peers.envelope import (
    CHIEF,
    PeerMessage,
    mail_row,
    new_id,
    render,
    session_label,
)
from chief.persistence.models import PeerMessageRow
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.squads.board import Messenger
from chief.squads.task_rules import live, seen_by, sees_only_own
from chief.squads.task_text import go_text, results_text


async def go_mail(
    messenger: Messenger,
    squad: Squad,
    before: Mapping[int, SquadTask],
    after: Mapping[int, SquadTask],
) -> tuple[list[PeerMessageRow], list[PeerMessageRow]]:
    """Write to each assignee whose task a change makes ready.

    Args:
        messenger: Labels the leader's words.
        squad: The squad whose board changed.
        before: The board before the change, with members only.
        after: The settled board after it, likewise.

    Returns:
        Every row to store, and the ones among them that wake their reader.
    """
    stored: list[PeerMessageRow] = []
    wakes: list[PeerMessageRow] = []
    for task, key in _woken(before, after):
        # A sibling's result is member-to-member talk, which an isolated squad forbids.
        results = "" if sees_only_own(squad, key) else results_text(task, after)
        if results:
            stored.append(board_row(CHIEF, key, results, PEER))
        label = await messenger.label(squad.leader, key)
        seen = seen_by(squad, key, after)[task.number]
        text = go_text(seen, temporary=key in squad.temporary)
        go = board_row(squad.leader, key, text, label)
        stored.append(go)
        wakes.append(go)
    return stored, wakes


def board_row(
    sender: str, to: str, text: str, label: str, squad_key: str | None = None
) -> PeerMessageRow:
    """Build a stored message from a task change, as its receiver will read it.

    Args:
        sender: The session it is from, or chief.
        to: The receiving session.
        text: The message body.
        label: Who the receiver's transcript says it is from.
        squad_key: The squad it reports a member's finish in, if it does.
    """
    message = PeerMessage(new_id(), sender, to, text, squad_key=squad_key)
    source = sender if sender == CHIEF else session_label(sender)
    # A session that reaches a non-owner is labelled SYSTEM, as chief itself is.
    rendered = render(message, source, untrusted=label == SYSTEM and sender != CHIEF)
    return mail_row(message, rendered, label)


def _woken(
    before: Mapping[int, SquadTask], after: Mapping[int, SquadTask]
) -> list[tuple[SquadTask, str]]:
    """Each task and assignee a change makes live: the pairs to wake."""
    pairs: list[tuple[SquadTask, str]] = []
    for number, task in sorted(after.items()):
        prev = before.get(number)
        fresh = live(task) - (live(prev) if prev is not None else set())
        pairs += [(task, key) for key in sorted(fresh)]
    return pairs
