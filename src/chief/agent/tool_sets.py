"""Which tools a session is offered, from its Settings.yaml ``tools`` block.

A chat with no ``tools`` block is offered every tool. ``set`` names a tool list,
or several (``tool_profiles``, or the built-in ``texting``): a tool is offered
only if every named list admits it. ``on`` adds extra names on top of the list,
and ``off`` takes names away, each marked with the session that took it. An
unknown list, or one with no ``allow``, offers only the reporting tools. A chat
with other people (anyone but the owner) takes ``texting`` when it names no list, and
always keeps ``send_msg`` in place of the reporting tools. Only the owner picks a
chat's list, so a list may offer it anything; ``steer_words`` says what the panel
warns about. A bad block is treated as an unknown list. The block is read live,
so an edit applies to the next model call.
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

# Every tool but these lets the people in a chat steer the owner's machine, chats or
# squads, so the panel warns about it: an MCP tool or one added later too.
_NOT_STEERABLE = frozenset({REPLY, SEND_MSG})
# What the panel warns with, for the tools with words of their own.
_STEERS = {
    "shell": "terminal commands, which reach past this chat",
    "write_file": "writing files in its own folder",
    "edit_file": "writing files in its own folder",
    "read_file": "reading files in its own folder",
    "session": "managing your chats",
    "squad": "running squads",
    FINISH: "squad reports",
    SQUAD_TASK: "squad reports",
    GROUP_CHAT: "group chats",
}
STEERS_OTHER = "running actions on this machine or in your chats"

# The built-in lists. config's tool_profiles may redefine texting, and must then
# give it an allow (config/coerce_profiles.py).
BUILT_IN_LISTS = {TEXTING: ToolProfile(allow=(REPLY,))}


def always_offered(name: str, *, other_people: bool) -> bool:
    """Tell whether a session keeps a tool whatever its ``tools`` block says.

    Args:
        name: The tool's name.
        other_people: Whether the session's chat reaches anyone but the owner.
    """
    return name == SEND_MSG if other_people else name in REPORTING_TOOLS


def steer_words(tool: str) -> str | None:
    """Say what a tool lets a chat's people steer, None for one that is safe.

    Args:
        tool: The tool's name.
    """
    return None if tool in _NOT_STEERABLE else _STEERS.get(tool, STEERS_OTHER)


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
        if always_offered(name, other_people=other_people):
            return True
        return self._listed(
            thread_key, name, other_people=other_people
        ) and name not in self.off(thread_key)

    def _listed(self, thread_key: str, name: str, *, other_people: bool) -> bool:
        """Whether a session's lists and ``on`` offer a tool, whatever is off."""
        if self._files.tools(thread_key) is LOCKED_TOOLS:
            return False
        names = self.chosen(thread_key, other_people=other_people)
        if names is None:
            return True
        profiles = self._profiles(names)
        if profiles is None:
            return False
        return name in self._on(thread_key) or _admitted(name, profiles)

    def _on(self, thread_key: str) -> list[str]:
        """The tool names a session's ``on`` adds to its lists."""
        on = (self._files.tools(thread_key) or {}).get("on")
        return list(on) if isinstance(on, list) else []

    def offers_more(
        self, source: str, target: str, tool_names: list[str], *, other_people: bool
    ) -> bool:
        """Tell whether ``source``'s settings offer a tool ``target``'s lists leave out.

        A tool only switched off in ``target`` does not count.

        Args:
            source: The session whose settings a new chat would copy.
            target: The session to compare it with.
            tool_names: Every registered tool's name.
            other_people: Whether ``target``'s chat reaches anyone but the owner.
        """
        # Patterns and `on` names stand for tools no server registers now but may later.
        patterns = [
            pattern
            for profile in self._lists.values()
            for pattern in (*profile.allow, *profile.deny)
        ]
        return any(
            self.admits(source, name, other_people=other_people)
            and not always_offered(name, other_people=other_people)
            and not self._listed(target, name, other_people=other_people)
            for name in ("*", *tool_names, *patterns, *self._on(source))
        )

    def steerable(self, names: list[str]) -> list[str]:
        """Say in words what a choice of lists would let a chat's people steer."""
        profiles = self._profiles(names)
        if profiles is None:
            return []
        exact = next((p.allow for p in profiles if not _has_glob(p.allow)), None)
        tools = _STEERS if exact is None else exact
        words = [steer_words(tool) for tool in tools if _admitted(tool, profiles)]
        if exact is None:
            # A pattern also offers tools that are not registered yet.
            words.append(STEERS_OTHER)
        return list(dict.fromkeys(filter(None, words)))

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
        """Return the first list a session names that is unknown or empty, if any.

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


def _has_glob(patterns: tuple[str, ...]) -> bool:
    """Whether any pattern is more than one tool's name."""
    return any(char in pattern for pattern in patterns for char in "*?[")


def _admitted(name: str, profiles: list[ToolProfile]) -> bool:
    """Whether every one of the lists offers ``name``."""
    return all(matches(name, p.allow) and not matches(name, p.deny) for p in profiles)
