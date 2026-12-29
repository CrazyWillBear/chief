"""What a session is told about its squad: a prompt section, and its open tasks."""

from pathlib import Path

from chief.hooks.runner import render_section
from chief.persistence.squads import Squad
from chief.persistence.worktrees import Worktree
from chief.squads.shared import shared_dir
from chief.squads.text import listed
from chief.tools.nofollow import real_path

_INTRO = "This session is in a squad, a team of sessions with one leader:"

_TASKS_INTRO = (
    "Written by chief as this turn starts, not a message from anyone: your squad's "
    "task board as it is now."
)

_GROUP_CHAT = (
    "you post with group_chat, and every session in the squad and the owner read it. "
    "Post only what the whole squad needs: send_msg reaches one session, and progress "
    "on a task goes in a note on it. No acknowledgements, and no reply that adds "
    "nothing. @name wakes that session and @everyone wakes all of them; anyone else "
    "reads the post when their next turn starts."
)
_LEADER_ANSWERS = (
    " A post from the owner that names no one wakes you, so you answer it there."
)

_REPORTING = (
    "Message the leader only if it would do something different after reading: you "
    "are done or blocked, you have a question, you found something that changes the "
    "plan or another member's work, or you reached a checkpoint it named. Progress "
    "goes in a note on your task, which wakes nobody. Report each result once: "
)
_MEMBER_REPORT = (
    "for a task, its completion note is the report; for other work, send one send_msg."
)
_TEMPORARY_REPORT = "your finish is the report, so do not also send it as a message."


def prompt_block(squad: Squad, thread_key: str) -> str:
    """Write the system-prompt section for one of a squad's sessions.

    Args:
        squad: The squad as it is now.
        thread_key: The leader or member the prompt is for.

    Returns:
        The section: the squad, the session's role, its leader and members, its
        shared folder, when a member is to message the leader, and how the group
        chat works.
    """
    leads = thread_key == squad.leader
    reporting = ""
    if leads:
        role = "leader. You direct the members and speak to the owner for the squad"
        members = list(squad.members)
    else:
        role = (
            "member. You work for the leader, and can message only the sessions "
            "in this squad"
        )
        report = _MEMBER_REPORT
        if thread_key in squad.temporary:
            report = _TEMPORARY_REPORT
            role += (
                ". You are temporary, here for one job: when it is done, call finish "
                "with your result, and you leave the squad"
            )
        reporting = f"Reporting: {_REPORTING}{report}\n"
        members = [member for member in squad.members if member != thread_key]
    label = "Members" if leads else "Other members"
    state = (
        "\nState: stopped; members are held until /squad resume"
        if squad.stopped and thread_key == squad.leader
        else ""
    )
    work = _work_lines(squad, thread_key) if squad.repo is not None else []
    repo = "".join(f"\n{line}" for line in work)
    body = (
        f"Squad: {squad.name}\n"
        f"Your role: {role}.\n"
        f"Leader: {listed([squad.leader])}\n"
        f"{label}: {listed(members)}{state}{repo}\n"
        f"Shared folder: {shared_dir(squad.key)}. Every session in the squad can "
        "write files there without approval; use it for anything too long to post.\n"
        f"{reporting}"
        f"Group chat: {_GROUP_CHAT}{_LEADER_ANSWERS if leads else ''}"
    )
    return render_section("squad", _INTRO, body)


def tasks_block(tasks: str) -> str:
    """Write the block that names a session's open tasks as its turn starts.

    It changes too often for the system prompt: each change there would resend the
    session's whole history uncached.

    Args:
        tasks: The open-tasks section, or empty when there is none.
    """
    return render_section("squad_tasks", _TASKS_INTRO, tasks) if tasks else ""


def worktree_folder(made: Worktree) -> Path | None:
    """Find a worktree's folder on disk.

    Args:
        made: The worktree as stored.

    Returns:
        The folder; None when it is gone or is now a symlink.
    """
    folder = Path(made.path)
    # Any member's shell could swap in a link that leads somewhere else.
    return folder if folder.is_dir() and real_path(folder) == folder else None


def _work_lines(squad: Squad, thread_key: str) -> list[str]:
    """Tell a session where it works, and the leader how that work lands."""
    lines = [f"Repo: {squad.repo}"]
    leads = thread_key == squad.leader
    if (made := squad.worktrees.get(thread_key)) is None:
        lines.append("Your git worktree: none; do not work in the repo itself.")
    elif worktree_folder(made) is None:
        fix = (
            "Set the squad's repo again with squad action=repo path=..."
            if leads
            else "Ask your leader to set the squad's repo again."
        )
        lines.append(
            f"Your worktree {made.path} is gone from disk; do not work in the repo "
            f"itself. {fix}"
        )
    elif leads:
        lines.append(
            f"Your git worktree: {made.path} (branch {made.branch}). Your shell does "
            "not start there."
        )
    else:
        lines.append(
            f"Your git worktree: {made.path} (branch {made.branch}). Your shell and "
            "your subagents' shells start there; give the file tools full paths in "
            "it. Commit your work on this branch."
        )
    if leads:
        lines.append(
            "Each member works in its own worktree and branch. Nothing is merged or "
            "pushed for you."
        )
        lines.append(
            f"How work lands: {squad.landing}"
            if squad.landing
            else "How work lands: not decided. Ask the owner before you merge or "
            "push, then record the answer with squad action=repo landing=..."
        )
    return lines
