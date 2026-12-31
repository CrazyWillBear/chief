"""Per-thread MCP tool visibility globs: opt-in tools shown, any MCP tool hidden."""

from collections.abc import Callable

from chief.persistence.session_files import SessionFiles
from chief.tools import matches


def mcp_hidden(name: str, registered: set[str], hidden: tuple[str, ...]) -> bool:
    """Whether a session's hide globs drop this tool; a native tool never is.

    Args:
        name: The tool's name.
        registered: Registered names of every MCP tool.
        hidden: The session's hide globs, which win over opt-in ones.
    """
    return name in registered and matches(name, hidden)


def mcp_offered(
    name: str,
    *,
    opt_in: set[str],
    registered: set[str],
    shown: tuple[str, ...],
    hidden: tuple[str, ...],
    named: Callable[[str], bool],
) -> bool:
    """Whether a session with these MCP globs is offered a tool.

    Args:
        name: The tool's name.
        opt_in: Registered names of ``opt_in`` servers' tools.
        registered: Registered names of every MCP tool.
        shown: The session's opt-in globs.
        hidden: The session's hide globs.
        named: Whether the session's permission groups name a tool
            (:meth:`chief.agent.tool_sets.ToolSets.names_tool`).
    """
    if mcp_hidden(name, registered, hidden):
        return False
    return name not in opt_in or matches(name, shown) or named(name)


class McpGlobs:
    """Live, persisted per-thread MCP globs plus the registered-name sets.

    ``opt_in`` and ``registered`` are shared, live sets ``McpManager`` fills:
    the names of ``opt_in`` servers' tools, and of every MCP tool. A thread's
    *shown* globs list which ``opt_in`` tools it sees besides those its permission
    groups name (none by default); its
    *hidden* globs drop MCP tools from it, and win over the shown ones. A thread
    not loaded yet has the globs in its file, which its session will start with.
    """

    def __init__(self, files: SessionFiles) -> None:
        """Start with no threads loaded.

        Args:
            files: Where each thread's globs persist, in its ``Settings.yaml``.
        """
        self._files = files
        self.opt_in: set[str] = set()
        self.registered: set[str] = set()
        self._shown: dict[str, tuple[str, ...]] = {}
        self._hidden: dict[str, tuple[str, ...]] = {}

    def load(self, thread_key: str) -> None:
        """Read a thread's stored globs into the live maps.

        Args:
            thread_key: The thread whose session is being created.
        """
        self._shown[thread_key] = self._files.mcp(thread_key, "shown")
        self._hidden[thread_key] = self._files.mcp(thread_key, "hidden")

    def forget(self, thread_key: str) -> None:
        """Drop the live globs a deleted thread left under this key.

        Args:
            thread_key: The thread being made anew.
        """
        self._shown.pop(thread_key, None)
        self._hidden.pop(thread_key, None)

    def shown(self, thread_key: str) -> tuple[str, ...]:
        """The globs over ``opt_in`` MCP tools a thread sees (none by default).

        Args:
            thread_key: The thread.

        Returns:
            Its opt-in globs.
        """
        if thread_key not in self._shown:
            return self._files.mcp(thread_key, "shown")
        return self._shown[thread_key]

    def hidden(self, thread_key: str) -> tuple[str, ...]:
        """The globs over MCP tools a thread never sees (none by default).

        Args:
            thread_key: The thread.

        Returns:
            Its hide globs.
        """
        if thread_key not in self._hidden:
            return self._files.mcp(thread_key, "hidden")
        return self._hidden[thread_key]

    def set_shown(self, thread_key: str, globs: tuple[str, ...]) -> None:
        """Set a thread's opt-in globs, live and persisted; () clears them.

        Args:
            thread_key: The thread.
            globs: Its new opt-in globs.

        Raises:
            OSError: The file could not be written; the live globs are unchanged.
        """
        self._files.set_mcp(thread_key, "shown", globs)
        self._shown[thread_key] = globs

    def set_hidden(self, thread_key: str, globs: tuple[str, ...]) -> None:
        """Set a thread's hide globs, live and persisted; () clears them.

        Args:
            thread_key: The thread.
            globs: Its new hide globs.

        Raises:
            OSError: The file could not be written; the live globs are unchanged.
        """
        self._files.set_mcp(thread_key, "hidden", globs)
        self._hidden[thread_key] = globs
