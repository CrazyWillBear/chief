"""Which tools a session is offered, from its Settings.yaml ``tools`` block.

A chat with no ``tools`` block is offered every tool. ``set`` names a tool list,
or several (``tool_profiles``, or the built-in ``texting``): a tool is offered
only if every named list admits it. ``on`` adds extra names on top of the list,
and ``off`` takes names away, each marked with the session that took it. An
unknown list, or one with no ``allow``, offers only the reporting tools. A chat
with other people (anyone but the owner) takes ``texting`` when it names no list,
and no list or switch can offer it a tool in ``OWNER_TOOLS``. A bad block offers
only the reporting tools. The block is read live, so an edit applies to the next
model call.
"""

from collections.abc import Mapping

from chief.agent.reply_reminder import GROUP_CHAT
from chief.config.schema import TEXTING, ToolProfile
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles
from chief.recipients import REPLY
from chief.tools.registry import matches

# The squad tools' names. They live here, not in squads, because agent cannot
# import squads; squads imports them from here.
FINISH = "finish"
SQUAD_TASK = "squad_task"
SEND_MSG = "send_msg"

# Tools a session always keeps: reporting back, and talking to the owner or a
# peer. Taking one away would leave a session unable to report.
REPORTING_TOOLS = frozenset({FINISH, SQUAD_TASK, GROUP_CHAT, SEND_MSG})

# Tools no list and no switch offers a chat with other people: they read or write
# the owner's machine or data, reach other chats, or report to the owner.
OWNER_TOOLS = frozenset(
    {
        "shell",
        "write_file",
        "edit_file",
        "read_file",
        "session",
        "squad",
        "text_owner",
        FINISH,
        SQUAD_TASK,
        GROUP_CHAT,
    }
)

# The built-in lists. config's tool_profiles may redefine texting, and must then
# give it an allow (config/coerce_profiles.py).
BUILT_IN_LISTS = {TEXTING: ToolProfile(allow=(REPLY,))}


class ToolSets:
    """Answers which tools a session is offered now; see the module docstring."""

    def __init__(
        self,
        files: SessionFiles,
        profiles: Mapping[str, ToolProfile] | None = None,
    ) -> None:
        """Create the answerer over a chat's settings.

        Args:
            files: The per-chat settings store the ``tools`` block lives in.
            profiles: The configured ``tool_profiles``; the built-in lists are
                kept under names they do not redefine.
        """
        self._files = files
        self._lists = {**BUILT_IN_LISTS, **(profiles or {})}

    def admits(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Tell whether a session is offered a tool now.

        Args:
            thread_key: The session.
            name: The tool's name.
            other_people: Whether the session's chat reaches anyone but the owner.
        """
        block = self._files.tools(thread_key)
        if block is LOCKED_TOOLS:
            return not other_people and name in REPORTING_TOOLS
        if not other_people and name in REPORTING_TOOLS:
            return True
        names = self.chosen(thread_key, other_people=other_people)
        if names is None:
            return name not in self.off(thread_key)
        profiles = self._profiles(names)
        if profiles is None:
            return False
        if other_people:
            if name == SEND_MSG:
                return True
            if name in OWNER_TOOLS:
                return False
        if name in self.off(thread_key):
            return False
        on = block.get("on") if isinstance(block, dict) else None
        if isinstance(on, list) and name in on:
            return True
        return all(
            matches(name, p.allow) and not matches(name, p.deny) for p in profiles
        )

    def chosen(self, thread_key: str, *, other_people: bool) -> list[str] | None:
        """Return the list names a session is offered from, None for every tool.

        Args:
            thread_key: The session.
            other_people: Whether the session's chat reaches anyone but the owner;
                such a chat with no list named takes ``texting``.
        """
        block = self._files.tools(thread_key)
        if not isinstance(block, dict) or "set" not in block:
            return [TEXTING] if other_people else None
        value = block["set"]
        return (
            [str(name) for name in value] if isinstance(value, list) else [str(value)]
        )

    def list_problem(self, thread_key: str, *, other_people: bool) -> str | None:
        """Return the first list name a session names that offers nothing, if any.

        Args:
            thread_key: The session.
            other_people: As for ``chosen``.
        """
        for name in self.chosen(thread_key, other_people=other_people) or ():
            if self._profiles([name]) is None:
                return name
        return None

    def list_names(self) -> list[str]:
        """Return the names of the lists a chat can be given, sorted."""
        return sorted(name for name, profile in self._lists.items() if profile.allow)

    def off(self, thread_key: str) -> dict[str, str]:
        """Return the tools taken from a session, each with who took it.

        Args:
            thread_key: The session.
        """
        block = self._files.tools(thread_key)
        if block is None or block is LOCKED_TOOLS:
            return {}
        off = block.get("off")
        return dict(off) if isinstance(off, dict) else {}

    def set_off(self, thread_key: str, off: dict[str, str]) -> None:
        """Replace the tools taken from a session; {} gives every tool back.

        Args:
            thread_key: The session.
            off: Tool name to the session that took it.

        Raises:
            OSError: The session's ``tools`` block is bad, or the write failed.
        """
        self._files.set_tools_off(thread_key, off)

    def set_list(self, thread_key: str, names: list[str]) -> None:
        """Choose the lists a session is offered from; [] gives every tool back.

        Args:
            thread_key: The session.
            names: The list names; the owner's panel passes one.

        Raises:
            OSError: The session's ``tools`` block is bad, or the write failed.
        """
        self._files.set_tools_list(thread_key, names)

    def _profiles(self, names: list[str]) -> list[ToolProfile] | None:
        """Return the named lists, or None if one is unknown or has no allow."""
        found = [self._lists.get(name) for name in names]
        usable = [p for p in found if p is not None and p.allow]
        return usable if len(usable) == len(names) and usable else None
