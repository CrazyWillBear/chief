"""What the owner is asked before a change to a permission group gives more."""

from collections.abc import Callable, Mapping, Sequence

from chief.agent.tool_sets import ToolSets
from chief.config import ToolProfile
from chief.config.schema import TEXTING
from chief.persistence.session_files import SessionFiles
from chief.web.group_moves import NO_SQUADS, Squads

#: What is asked before a group gives the internet, whoever is in its chats.
ONLINE = (
    "Every chat with this group could use the internet from the terminal without "
    "asking you. That also reaches other programs on this computer and your home "
    "network."
)
#: The same where a group takes another's place: the lines after it say for whom.
MOVED_ONLINE = (
    "These could use the internet from the terminal without asking you. That also "
    "reaches other programs on this computer and your home network:"
)


def gives_net(group: ToolProfile | None) -> bool:
    """Whether a group gives its chats the internet without asking.

    Args:
        group: The group; None for one there is not.
    """
    if group is None or group.for_subagents:
        return False
    return group.permissions.internet == "yes"


class GroupQuestions:
    """Words the questions; the change that needs one is refused until it is agreed."""

    def __init__(
        self,
        tool_sets: ToolSets,
        files: SessionFiles,
        tool_names: Callable[[], list[str]],
    ) -> None:
        """Bind to what tells who would get what.

        Args:
            tool_sets: The groups as chief runs them now.
            files: Each chat's settings.
            tool_names: Every registered tool's name.
        """
        self._sets = tool_sets
        self._files = files
        self._tool_names = tool_names

    def ask(
        self,
        moves: Mapping[str, list[str]],
        lists: Mapping[str, ToolProfile],
        others: Sequence[str],
        agreed: str,
        online: Sequence[str],
    ) -> str | None:
        """Ask about each chat whose other people could newly steer or read more.

        A chat made later starts on the default group, so it is asked about too.
        ``online`` is what is asked about the internet, whoever is in the chats. None
        when there is nothing to ask, or ``agreed`` has every line of it: it has more
        when squads were moved since.

        Args:
            moves: The groups each chat to move is to have.
            lists: The groups as the change leaves them.
            others: The chats with other people in them.
            agreed: The question the owner said yes to, "" for none.
            online: The lines about the internet.
        """
        lines = []
        for thread in (*others, None):
            if thread is None:
                names = [TEXTING]
            else:
                names = moves.get(thread) or self._sets.chosen(
                    thread, other_people=True
                )
            words = self._sets.newly_steerable(thread, names, lists, self._tool_names())
            if words:
                who = thread or "New chats with other people"
                lines.append(f"{who}: {', '.join(words)}")
        if lines:
            lines.insert(0, "Other people in these chats could newly steer:")
        lines = [*online, *lines]
        return "\n".join(lines) if {*lines} - {*agreed.split("\n")} else None

    def ask_default(
        self, names: Sequence[str], lists: Mapping[str, ToolProfile], agreed: str
    ) -> str | None:
        """Ask about the internet where a new default for squad members newly gives it.

        Args:
            names: The new default groups.
            lists: The groups as the file has them.
            agreed: As for :meth:`ask`.
        """
        online = self.newly_online({}, {}, names, NO_SQUADS, lists, [])
        # No group changes, so there is nothing else to ask.
        return self.ask({}, self._sets.lists, [], agreed, online)

    def newly_online(
        self,
        chats: Mapping[str, list[str]],
        squads: Mapping[str, list[str]],
        default: Sequence[str] | None,
        had: Squads,
        lists: Mapping[str, ToolProfile],
        others: Sequence[str],
    ) -> list[str]:
        """Ask about the internet for who gets it as another group takes one's place.

        Args:
            chats: The groups each chat to move is to have.
            squads: Those each squad to move is to start new members on.
            default: The new default for new squad members, None if it stays.
            had: Those each squad has now.
            lists: The groups as the change leaves them.
            others: The chats with other people, which are asked about one by one.
        """

        def newly(before: object, after: Sequence[str]) -> bool:
            now = self._sets.given({"set": before}, other_people=False)
            then = self._sets.given({"set": [*after]}, other_people=False, lists=lists)
            return then.internet == "yes" != now.internet

        # So that no chat's key reads like the line of a squad, which is agreed apart.
        found = [
            f"Chat {thread}"
            for thread, names in chats.items()
            if thread not in others
            and self._files.permissions(thread).internet is None
            and newly((self._files.tools(thread) or {}).get("set"), names)
        ]
        found += [
            f"New members of squad {squad}"
            for squad, names in squads.items()
            if newly([*had[squad]], names)
        ]
        if default and newly([*self._sets.new_members], default):
            found.append("New squad members, by default")
        return [MOVED_ONLINE, *found] if found else []
