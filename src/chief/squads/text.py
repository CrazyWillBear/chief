"""What squads are called and what sessions are told about theirs."""

from collections.abc import Iterable

from chief.hooks.runner import render_section
from chief.persistence.session_files import nameable
from chief.persistence.squads import Squad

WEB_PREFIX = "web:"
CARD_WARNING = (
    "auto mode does not cover this squad, so expect more approval cards: install "
    "the auto-tool-approval package, or send /auto-mode-this-session on in its "
    "leader's chat"
)
_INTRO = "This session is in a squad, a team of sessions with one leader:"


class SquadError(ValueError):
    """A squad change was refused; the message is for whoever asked."""


class SquadFullError(SquadError):
    """A squad is at its member limit, so a new member was refused."""


def clean_name(name: str) -> str:
    """Check a new squad's or session's name.

    Args:
        name: The name as asked for.

    Returns:
        It with runs of whitespace collapsed.

    Raises:
        SquadError: If a command could not name it later.
    """
    name = " ".join(name.split())
    if not name:
        raise SquadError("a name can't be empty")
    if name.startswith("-") or ":" in name or '"' in name or not name.isprintable():
        raise SquadError(
            f"{name!r} can't be a new name: it may not start with '-' or contain "
            "':' or '\"'"
        )
    if not nameable(WEB_PREFIX + name):
        raise SquadError("that name is too long")
    return name


def short_name(thread_key: str) -> str:
    """Name a session the way commands take it: its key without ``web:``.

    Args:
        thread_key: The session's thread key.
    """
    return thread_key.removeprefix(WEB_PREFIX)


def short_names(thread_keys: Iterable[str]) -> str:
    """Name sessions for a reply or a card: their keys without ``web:``, comma-joined.

    Args:
        thread_keys: The sessions' thread keys.
    """
    return ", ".join(short_name(key) for key in thread_keys) or "none"


def as_argument(name: str) -> str:
    """Quote a name for use in a ``/squad`` command, if it needs it.

    Args:
        name: A squad's or session's name.
    """
    return f'"{name}"' if " " in name else name


def leader_choices(squad: Squad) -> str:
    """Say why a leader can't go yet, and the three ways to settle it.

    Args:
        squad: A squad that still has members.
    """
    name = as_argument(squad.name)
    member = as_argument(short_name(next(iter(squad.members))))
    return (
        f"it leads squad {squad.name}, which still has members. Choose one first: "
        f"promote a member (/squad leader {name} {member}), "
        f"create a new leader session (/squad leader {name} <new name>), "
        f"or delete the squad (/squad delete {name})"
    )


def _listed(threads: list[str]) -> str:
    return ", ".join(" ".join(thread.split()) for thread in threads) or "none yet"


def leader_only(squad: Squad, member: str) -> str:
    """Send someone who tried to write to a member to its leader instead.

    Args:
        squad: The member's squad.
        member: The member.
    """
    return (
        f"{_listed([member])} is a member of squad {squad.name} and takes messages "
        f"only from its squad; write to its leader, {_listed([squad.leader])}"
    )


def inside_only(squad: Squad) -> str:
    """Refuse a member that aims outside its squad.

    Args:
        squad: The member's squad.
    """
    return (
        f"a member of squad {squad.name} can reach only sessions in the squad; "
        f"ask its leader, {_listed([squad.leader])}"
    )


def wipe_refusal(squad: Squad, target: str) -> str:
    """Refuse to erase a squad's session for anyone but its leader.

    Args:
        squad: The squad.
        target: The session in it.
    """
    return (
        f"{_listed([target])} is in squad {squad.name}; only the owner or the "
        f"squad's leader, {_listed([squad.leader])}, may delete or clear it"
    )


def prompt_block(squad: Squad, thread_key: str) -> str:
    """Write the system-prompt section for one of a squad's sessions.

    Args:
        squad: The squad as it is now.
        thread_key: The leader or member the prompt is for.

    Returns:
        The section: the squad, the session's role, its leader and members.
    """
    if thread_key == squad.leader:
        role = "leader. You direct the members and speak to the owner for the squad"
        members = list(squad.members)
    else:
        role = (
            "member. You work for the leader, and can message only the sessions "
            "in this squad"
        )
        members = [member for member in squad.members if member != thread_key]
    body = [
        f"Squad: {squad.name}",
        f"Your role: {role}.",
        f"Leader: {_listed([squad.leader])}",
    ]
    label = "Members" if thread_key == squad.leader else "Other members"
    body.append(f"{label}: {_listed(members)}")
    if squad.repo is not None:
        body += _work_lines(squad, thread_key)
    return render_section("squad", _INTRO, "\n".join(body))


def _work_lines(squad: Squad, thread_key: str) -> list[str]:
    """Tell a session where it works, and the leader how that work lands."""
    lines = [f"Repo: {squad.repo}"]
    leads = thread_key == squad.leader
    if (made := squad.worktrees.get(thread_key)) is None:
        lines.append("Your git worktree: none; do not work in the repo itself.")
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


def repo_text(squad: Squad) -> str:
    """Describe a squad's repo and worktrees, for a reply.

    Args:
        squad: The squad as it is now.
    """
    if squad.repo is None:
        return f"squad {squad.name} has no repo"
    lines = [
        f"squad {squad.name} works on {squad.repo}",
        f"how work lands: {squad.landing or 'not decided'}",
    ]
    for key in (squad.leader, *squad.members):
        made = squad.worktrees.get(key)
        where = f"{made.path} (branch {made.branch})" if made else "no worktree"
        lines.append(f"{short_name(key)}: {where}")
    return "\n".join(lines)


def summary(squad: Squad, old_leader: str) -> str:
    """Write a new leader's first message.

    Args:
        squad: The squad as it is now.
        old_leader: The session it replaces.
    """
    fate = "is now a member" if old_leader in squad.members else "has left the squad"
    return (
        f"You now lead squad {squad.name}.\n"
        f"Members: {_listed(list(squad.members))}\n"
        f"The leader before you, {_listed([old_leader])}, {fate}."
    )
