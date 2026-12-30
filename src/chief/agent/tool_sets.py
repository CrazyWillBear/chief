"""Which tools a session is offered, from its Settings.yaml ``tools`` block.

A chat with no ``tools`` block is offered every tool. ``off`` takes named tools
away, each marked with the session that took it. ``set`` and ``on`` narrow the
offer to the reporting tools plus the ``on`` names; a profile name in ``set``
is not read yet. A bad block offers only the reporting tools. The block is read
live, so an edit applies to the next model call.
"""

from chief.agent.reply_reminder import GROUP_CHAT
from chief.persistence.session_files import LOCKED_TOOLS, SessionFiles

# The squad tools' names. They live here, not in squads, because agent cannot
# import squads; squads imports them from here.
FINISH = "finish"
SQUAD_TASK = "squad_task"

# Tools a session always keeps: reporting back, and talking to the owner or a
# peer. Taking one away would leave a session unable to report.
REPORTING_TOOLS = frozenset({FINISH, SQUAD_TASK, GROUP_CHAT, "send_msg"})


class ToolSets:
    """Answers which tools a session is offered now; see the module docstring."""

    def __init__(self, files: SessionFiles) -> None:
        """Create the answerer over a chat's settings.

        Args:
            files: The per-chat settings store the ``tools`` block lives in.
        """
        self._files = files

    def admits(self, thread_key: str, name: str) -> bool:
        """Tell whether a session is offered a tool now.

        Args:
            thread_key: The session.
            name: The tool's name.
        """
        block = self._files.tools(thread_key)
        if block is None:
            return True
        if block is LOCKED_TOOLS:
            return name in REPORTING_TOOLS
        if name in self.off(thread_key):
            return False
        if "set" not in block:
            return True
        on = block.get("on")
        return name in REPORTING_TOOLS or (isinstance(on, list) and name in on)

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
            ValueError: The session's ``tools`` block is bad.
            OSError: The write failed.
        """
        self._files.set_tools_off(thread_key, off)
