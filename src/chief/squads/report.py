"""The ``members`` report: each session of a squad, and what it is doing now."""

from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.squads.text import short_name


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
    roles = [(squad.leader, "leader"), *((key, "member") for key in squad.members)]
    lines = []
    for thread, role in roles:
        row = rows.get(thread, {})
        model = row.get("model") or manager.default_model
        last = row.get("last") or "never"
        state = _state(thread, manager, approvals)
        lines.append(
            f"- {short_name(thread)} ({role}, model {model}): {state}; "
            f"last active {last}{_open_tasks(thread, tasks)}"
        )
    return "\n".join(lines)


def _open_tasks(thread: str, tasks: list[SquadTask]) -> str:
    """Name a session's open tasks, or nothing when it has none."""
    mine = [task for task in tasks if task.open and thread in task.assignees]
    if not mine:
        return ""
    named = ", ".join(f"#{task.number} {task.name} ({task.status})" for task in mine)
    return f"; open tasks: {named}"


def _state(thread: str, manager: SessionManager, approvals: ApprovalBroker) -> str:
    """Whether a session is idle, working (and on which tool) or waiting on cards."""
    # By who asked: a member's card is shown, and answered, in its leader's thread.
    if cards := [c for c in approvals.open_cards() if c.thread_key == thread]:
        return "waiting for approval " + ", ".join(f"#{card.id}" for card in cards)
    session = manager.peek(thread)
    if session is None or not session.busy:
        return "idle"
    if session.current_tool is None:
        return "working"
    return f"working, running {session.current_tool}"
