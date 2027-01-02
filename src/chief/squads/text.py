"""What squads are called and what sessions are told about theirs."""

from collections.abc import Iterable

from chief.budget import SquadSpend
from chief.peers.envelope import CHIEF
from chief.peers.trust import SUBAGENT_PREFIX
from chief.persistence.session_dirs import nameable
from chief.persistence.squads import Squad

WEB_PREFIX = "web:"
EVERYONE = ("everyone", "all")  # an "@" and either of these names the whole squad
OWNER_NAME = "owner"
# A session or squad called one of these would read as someone else.
_KEPT_NAMES = {*EVERYONE, OWNER_NAME, f"the {OWNER_NAME}", "you"}
POST_CHARS = 8_000  # the longest post, and task description
LEADER_FIRST = "the leader stays first"
CARD_WARNING = (
    "auto mode does not cover this squad, so expect more approval cards: install "
    "the auto-tool-approval package, or send /auto-mode-this-session on in its "
    "leader's chat"
)
SHARES_INSTRUCTIONS = (
    "that chat gets the squad's Instructions.md, and the people in it could talk "
    "chief into repeating it, so keep nothing private there"
)


def cut_text(text: str, limit: int) -> str:
    """Shorten text to its first ``limit`` characters, marked with an ellipsis."""
    return text if len(text) <= limit else text[:limit] + "…"


class SquadError(ValueError):
    """A squad change was refused; the message is for whoever asked."""


class SquadFullError(SquadError):
    """A squad is at its member limit, so a new member was refused."""


class NeedsOwnerError(SquadError):
    """A session joins only with the owner's approval."""

    def __init__(self, thread_key: str) -> None:
        """Name the session.

        Args:
            thread_key: Its thread key.
        """
        super().__init__(f"{short_name(thread_key)} joins only if the owner approves")
        self.thread_key = thread_key


class KeepsCardsError(NeedsOwnerError):
    """The owner took the session out of auto mode."""


class OutsideError(NeedsOwnerError):
    """Someone other than the owner is in the session's chat."""


class WiderError(NeedsOwnerError):
    """The session has more than the squad's starting permission groups cover."""

    def __init__(self, thread_key: str, wider: list[str]) -> None:
        """Name the session and what it has past them.

        Args:
            thread_key: Its thread key.
            wider: Each such thing, in words.
        """
        super().__init__(thread_key)
        self.wider = wider


def limited(raw: str, limit: int, what: str) -> str:
    """Check the length of a text someone wrote.

    Args:
        raw: The text as given.
        limit: The most characters it may have.
        what: What it is, for the refusal.

    Returns:
        It without the space around it.

    Raises:
        SquadError: If it is too long.
    """
    text = raw.strip()
    if len(text) > limit:
        raise SquadError(f"the {what} is over {limit} characters")
    return text


def clean_name(name: str) -> str:
    """Check a new squad's or session's name.

    Args:
        name: The name as asked for.

    Returns:
        It with runs of whitespace collapsed.

    Raises:
        SquadError: If a command could not name it later, or chief uses it itself.
    """
    name = " ".join(name.split())
    if not name:
        raise SquadError("a name can't be empty")
    if name.startswith("-") or ":" in name or '"' in name or not name.isprintable():
        raise SquadError(
            f"{name!r} can't be a new name: it may not start with '-' or contain "
            "':' or '\"'"
        )
    if name.casefold() in _KEPT_NAMES:
        raise SquadError(f"{name!r} can't be a new name: chief uses that name itself")
    if not nameable(WEB_PREFIX + name):
        raise SquadError("that name is too long")
    return name


def short_name(thread_key: str) -> str:
    """Name a session the way commands take it: its key without ``web:``.

    Args:
        thread_key: The session's thread key.
    """
    return thread_key.removeprefix(WEB_PREFIX)


def reserved_problem(thread_key: str) -> str | None:
    """Say why a session can't lead, join or be a proxy if it is keyed as chief itself.

    Args:
        thread_key: The session's thread key.

    Returns:
        The refusal, or None for any other key.
    """
    # What it wrote, on a task say, would read as chief's own words.
    if thread_key != CHIEF:
        return None
    return f"the session keyed {thread_key!r} can't be used: that name is chief's own"


def subagent_problem(thread_key: str) -> str | None:
    """Say why a key that addresses a subagent's run can be no session's.

    Args:
        thread_key: The key asked for.

    Returns:
        The refusal, or None for any other key.
    """
    if not thread_key.startswith(SUBAGENT_PREFIX):
        return None
    return (
        f"{thread_key!r} is a subagent's id, not a session; only send_msg reaches "
        "a subagent"
    )


def spend_text(spend: SquadSpend, limit: float | None) -> str:
    """Say what a squad has spent, against its limit, for ``/squad list``."""
    cap = "no limit" if limit is None else f"limit ${limit:.2f}"
    note = "; some calls report no cost" if spend.uncosted else ""
    return f"spent ${spend.spent:.2f}, {cap}{note}"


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


def listed(threads: list[str]) -> str:
    """List thread keys for a session to read, each on one line, comma-joined.

    Args:
        threads: The thread keys.
    """
    return ", ".join(" ".join(thread.split()) for thread in threads) or "none yet"


def leader_only(squad: Squad, member: str) -> str:
    """Refuse an outsider that would wake or act on a member, and point it onward.

    Args:
        squad: The member's squad.
        member: The member.
    """
    return (
        f"{listed([member])} is a member of squad {squad.name}; only its squad can "
        "wake it on a schedule or act on it. send_msg still reaches it, or write to "
        f"its leader, {listed([squad.leader])}"
    )


def finished_only(thread_key: str) -> str:
    """Refuse to reach a session that has finished its one job.

    Args:
        thread_key: The finished session.
    """
    return f"{listed([thread_key])} has finished its job and can only be read"


def isolated_only(squad: Squad) -> str:
    """Refuse a member of a squad with members talk off, whoever it aims at.

    It names only the leader, so it says nothing about whether the target exists, nor
    what the squad is called: other people may be in the member's chat.

    Args:
        squad: The member's squad.
    """
    return f"members of this squad reach just the leader, {listed([squad.leader])}"


def inside_only(squad: Squad) -> str:
    """Refuse a member that aims outside its squad.

    Args:
        squad: The member's squad.
    """
    return (
        f"a member of squad {squad.name} can reach only sessions in the squad; "
        f"ask its leader, {listed([squad.leader])}"
    )


def wipe_refusal(squad: Squad, target: str) -> str:
    """Refuse to erase a squad's session for anyone but its leader.

    Args:
        squad: The squad.
        target: The session in it.
    """
    return (
        f"{listed([target])} is in squad {squad.name}; only the owner or the "
        f"squad's leader, {listed([squad.leader])}, may delete or clear it"
    )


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


def summary(squad: Squad, old_leader: str, open_tasks: str) -> str:
    """Write a new leader's first message.

    Args:
        squad: The squad as it is now.
        old_leader: The session it replaces.
        open_tasks: The section naming the squad's open tasks; empty for none.
    """
    fate = "is now a member" if old_leader in squad.members else "has left the squad"
    text = (
        f"You now lead squad {squad.name}.\n"
        f"Members: {listed(list(squad.members))}\n"
        f"The leader before you, {listed([old_leader])}, {fate}."
    )
    return f"{text}\n{open_tasks}" if open_tasks else text


def skipped_note(shielded: list[str]) -> str:
    """End a reply with the guarded chats a squad's delete skipped, if any."""
    if not shielded:
        return ""
    names = ", ".join(map(short_name, shielded))
    return f"; skipped {len(shielded)} guarded: {names}"


def kept_notice(kept: list[str]) -> str:
    """Tell the owner which chats a squad's delete kept, as they were busy."""
    names = ", ".join(short_name(key) for key in kept)
    return f"Deleted the squad, but kept these, still working: {names}"
