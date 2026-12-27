"""The system-prompt section that tells a session about its squad."""

from pathlib import Path

from chief.hooks.runner import render_section
from chief.persistence.squads import Squad
from chief.persistence.worktrees import Worktree
from chief.squads.shared import shared_dir
from chief.squads.text import listed
from chief.tools.nofollow import real_path

_INTRO = "This session is in a squad, a team of sessions with one leader:"

_BOARD = (
    "post with squad_post. Every post wakes the leader, and @name wakes that "
    "member; anyone else reads it when their next turn starts."
)
_LEADER_WAKES = (
    " Waking members is your job: when a post, yours or another's, matters to a "
    "member now, mention them in a post (@all for everyone)."
)


def prompt_block(squad: Squad, thread_key: str, tasks: str = "") -> str:
    """Write the system-prompt section for one of a squad's sessions.

    Args:
        squad: The squad as it is now.
        thread_key: The leader or member the prompt is for.
        tasks: The open-tasks section to end with, or empty when there is none.

    Returns:
        The section: the squad, the session's role, its leader and members, its
        shared folder, how its message board works and its open tasks.
    """
    leads = thread_key == squad.leader
    if leads:
        role = "leader. You direct the members and speak to the owner for the squad"
        members = list(squad.members)
    else:
        role = (
            "member. You work for the leader, and can message only the sessions "
            "in this squad"
        )
        if thread_key in squad.temporary:
            role += (
                ". You are temporary, here for one job: when it is done, call finish "
                "with your result, and you leave the squad"
            )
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
        f"Message board: {_BOARD}{_LEADER_WAKES if leads else ''}"
    )
    return render_section("squad", _INTRO, f"{body}\n{tasks}" if tasks else body)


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
            "set the squad's repo again with squad action=repo path=..."
            if leads
            else "ask your leader to set the squad's repo again."
        )
        lines.append(f"Your worktree {made.path} is gone from disk; {fix}")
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
