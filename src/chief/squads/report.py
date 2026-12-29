"""What the ``squad`` tool reports: a squad's sessions, and what a delete left."""

from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.squads.notices import card_items
from chief.squads.outcomes import Deletion
from chief.squads.text import short_name, short_names, skipped_note


async def member_report(
    squad: Squad,
    manager: SessionManager,
    approvals: ApprovalBroker,
    tasks: list[SquadTask],
) -> str:
    """One line per session of a squad, the leader first.

    Args:
        squad: The squad to report on.
        manager: Supplies each session's model, last activity and turn.
        approvals: Supplies the cards each session has open.
        tasks: The squad's task board; each member's open tasks are named.

    Returns:
        The report, one line per session.
    """
    rows = {row["thread"]: row for row in await manager.list_sessions()}
    lines = []
    for thread, role in roles(squad):
        row = rows.get(thread, {})
        model = row.get("model") or manager.default_model
        last = row.get("last") or "never"
        state = state_of(squad, thread, manager, approvals)
        lines.append(
            f"- {short_name(thread)} ({role}, model {model}): {state}; "
            f"last active {last}{_open_tasks(thread, tasks)}"
        )
    return "\n".join(lines)


def roles(squad: Squad) -> list[tuple[str, str]]:
    """Each session of a squad with its role, the leader first."""
    return [(squad.leader, "leader"), *((key, "member") for key in squad.members)]


def deletion_report(squad: Squad, deletion: Deletion, shielded: list[str]) -> str:
    """Say which of a deleted squad's sessions went with it and which stay.

    Args:
        squad: The squad as it was.
        deletion: What was deleted with it.
        shielded: The guarded sessions the owner was not asked about.
    """
    kept = [
        key for key in (squad.leader, *squad.members) if key not in deletion.sessions
    ]
    text = f"deleted squad {squad.name}"
    if deletion.sessions:
        text += f" and sessions {short_names(deletion.sessions)}"
    note = skipped_note([*shielded, *deletion.shielded])
    return f"{text}; kept {short_names(kept)}{note}"


def _open_tasks(thread: str, tasks: list[SquadTask]) -> str:
    """Name a session's open tasks, or nothing when it has none."""
    mine = [task for task in tasks if task.open and thread in task.assignees]
    if not mine:
        return ""
    named = ", ".join(f"#{task.number} {task.name} ({task.status})" for task in mine)
    return f"; open tasks: {named}"


def state_of(
    squad: Squad, thread: str, manager: SessionManager, approvals: ApprovalBroker
) -> str:
    """Say whether a squad's session waits on cards, works, is stopped or is idle.

    Args:
        squad: The squad the session is in.
        thread: The session's thread key.
        manager: Supplies whether the session is busy, and on which tool.
        approvals: Supplies the cards the session has open.

    Returns:
        ``held #N`` and ``waiting for approval #N``, or ``working``
        (``, running X`` on a tool), ``stopped`` or ``idle``.
    """
    # By who asked: a member's card is shown, and answered, in its leader's thread.
    if cards := [c for c in approvals.open_cards() if c.thread_key == thread]:
        return "; ".join(card_items(cards, held_as="held"))
    session = manager.peek(thread)
    if session is not None and session.busy:
        if session.current_tool is None:
            return "working"
        return f"working, running {session.current_tool}"
    # Stopping a squad holds its members; the leader keeps answering the owner.
    if squad.stopped and thread != squad.leader:
        return "stopped"
    return "idle"


def squad_line(squad: Squad) -> str:
    """Describe a squad in one line of the owner's list.

    Args:
        squad: The squad.
    """
    members = ", ".join(map(short_name, squad.members)) or "none yet"
    name = f"{squad.name} (stopped)" if squad.stopped else squad.name
    return f"squad {name}: led by {short_name(squad.leader)}; members: {members}"
