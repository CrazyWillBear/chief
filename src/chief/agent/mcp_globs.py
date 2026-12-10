"""Per-thread MCP tool visibility globs: opt-in tools shown, any MCP tool hidden."""

from chief.persistence.store import MessageStore


class McpGlobs:
    """Live, persisted per-thread MCP globs plus the registered-name sets.

    ``opt_in`` and ``registered`` are shared, live sets ``McpManager`` fills:
    the names of ``opt_in`` servers' tools, and of every MCP tool. A thread's
    *shown* globs list which ``opt_in`` tools it sees (none by default); its
    *hidden* globs drop MCP tools from it, and win over the shown ones.
    """

    def __init__(self, store: MessageStore) -> None:
        """Start with no threads loaded.

        Args:
            store: Where each thread's globs persist.
        """
        self._store = store
        self.opt_in: set[str] = set()
        self.registered: set[str] = set()
        self._shown: dict[str, tuple[str, ...]] = {}
        self._hidden: dict[str, tuple[str, ...]] = {}

    async def load(self, thread_key: str) -> None:
        """Read a thread's stored globs into the live maps.

        Args:
            thread_key: The thread whose session is being created.
        """
        self._shown[thread_key] = tuple(await self._store.mcp_tools(thread_key) or ())
        self._hidden[thread_key] = tuple(await self._store.mcp_hidden(thread_key) or ())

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

    async def set_shown(self, thread_key: str, globs: tuple[str, ...]) -> None:
        """Set a thread's opt-in globs, live and persisted; () clears them.

        Args:
            thread_key: The thread.
            globs: Its new opt-in globs.
        """
        self._shown[thread_key] = globs
        await self._store.set_mcp_tools(thread_key, list(globs) or None)

    async def set_hidden(self, thread_key: str, globs: tuple[str, ...]) -> None:
        """Set a thread's hide globs, live and persisted; () clears them.

        Args:
            thread_key: The thread.
            globs: Its new hide globs.
        """
        self._hidden[thread_key] = globs
        await self._store.set_mcp_hidden(thread_key, list(globs) or None)
