"""Per-thread MCP tool visibility globs: opt-in tools shown, any MCP tool hidden."""

from chief.persistence.session_files import SessionFiles


class McpGlobs:
    """Live, persisted per-thread MCP globs plus the registered-name sets.

    ``opt_in`` and ``registered`` are shared, live sets ``McpManager`` fills:
    the names of ``opt_in`` servers' tools, and of every MCP tool. A thread's
    *shown* globs list which ``opt_in`` tools it sees (none by default); its
    *hidden* globs drop MCP tools from it, and win over the shown ones.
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

    def shown(self, thread_key: str) -> tuple[str, ...]:
        """The globs over ``opt_in`` MCP tools a thread sees (none by default).

        Args:
            thread_key: The thread.

        Returns:
            Its opt-in globs.
        """
        return self._shown.get(thread_key, ())

    def hidden(self, thread_key: str) -> tuple[str, ...]:
        """The globs over MCP tools a thread never sees (none by default).

        Args:
            thread_key: The thread.

        Returns:
            Its hide globs.
        """
        return self._hidden.get(thread_key, ())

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
