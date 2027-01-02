"""The core's own gate rules, judged from a call's name and arguments.

Two questions, asked before any list, hook or judge: may only the owner approve
this call (the safety floor and ``gate.always_ask``), and does core allow it
outright (the offline shell, housekeeping, the MCP server ``exa``). ``gate.py``
enforces the answers, and also lets the owner's sessions
message each other (``peers.trust``) and a squad's write in its shared folder
(``squads.shared``), which take a thread lookup.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from chief.persistence.session_files import INSTRUCTIONS_FILE, SETTINGS_FILE
from chief.policy import normalize_handle
from chief.provider.base import ToolCall
from chief.recipients import recipients_of
from chief.tools.files import is_within
from chief.tools.nofollow import real_path

FILE_TOOLS = frozenset({"write_file", "edit_file"})
# ``text_owner`` refuses every thread but the owner's, so it reaches no one else.
_OUTRIGHT_TOOLS = frozenset(
    {
        "session",
        "text_owner",
        "finish",
        "schedule",
        "monitor",
        # It raises a card of its own, which says what it sets up.
        "chat_setup",
    }
)
# Folded, as a case-insensitive disk (macOS) opens any spelling of them.
_SESSION_FLOOR_NAMES = frozenset(
    name.casefold() for name in (SETTINGS_FILE, INSTRUCTIONS_FILE)
)
# Its tools run with no card. Adding a server is a floor write, so only the
# owner can make one by this name.
EXA_SERVER = "exa"

# Why a call is owner-only; also the prefix of its audit outcome.
FLOOR = "floor"
ALWAYS_ASK = "always_ask"


@dataclass(frozen=True)
class CoreRules:
    """What core knows about this box; the defaults allow and floor nothing.

    Attributes:
        instance: Directory the file tools resolve relative paths against.
        floor_paths: Safety files and dirs; writing one is owner-only.
        sessions: The sessions dir; each session's ``Settings.yaml`` and
            ``Instructions.md`` in it are on the floor too.
        prompt_files: Soul.md and the global Instructions.md, on the floor by any
            spelling of their names.
        housekeeping: Where a file write is allowed outright.
        private: Parts of ``housekeeping`` that are not.
        always_ask: Tools config marks owner-only (``gate.always_ask``).
        owner_handles: The owner's handles, normalized.
        shell_offline: Whether the shell is sandboxed off the network.
        mcp_servers: Each MCP tool's server name, filled by ``McpManager``
            (live). Never read it off the tool name: ``mcp_<server>_<tool>``
            is ambiguous.
    """

    instance: Path | None = None
    floor_paths: tuple[Path, ...] = ()
    sessions: Path | None = None
    prompt_files: tuple[Path, ...] = ()
    housekeeping: tuple[Path, ...] = ()
    private: tuple[Path, ...] = ()
    always_ask: frozenset[str] = frozenset()
    owner_handles: frozenset[str] = frozenset()
    shell_offline: bool = False
    mcp_servers: Mapping[str, str] = field(default_factory=dict)

    def pin(self, call: ToolCall) -> ToolCall:
        """Resolve a file write's path, so what is judged is what gets written.

        The tool then refuses any symlink in it (``tools/nofollow.py``), so a
        link swapped in after the check can't send the write elsewhere.

        Args:
            call: The tool call.

        Returns:
            ``call`` with its path resolved; any other call unchanged.
        """
        target = self.target(call)
        if target is None:
            return call
        path = str(real_path(target))
        return replace(call, arguments={**call.arguments, "path": path})

    def owner_only(self, call: ToolCall) -> str | None:
        """Say why only the owner may approve a call.

        Args:
            call: The tool call.

        Returns:
            :data:`FLOOR`, :data:`ALWAYS_ASK`, or None when the call is not
            owner-only.
        """
        target = self.target(call)
        if target is not None and (
            is_within(target, self.floor_paths)
            or self._is_session_file(target)
            or self._is_prompt_file(target)
        ):
            return FLOOR
        return ALWAYS_ASK if call.name in self.always_ask else None

    def allowed_outright(self, call: ToolCall) -> bool:
        """Say whether core allows a call with no card and no hook.

        Args:
            call: The tool call; :meth:`owner_only` must have passed it first.

        Returns:
            True for the offline shell, the housekeeping and exa tools, text to
            the owner, and a file write in ``housekeeping``.
        """
        if call.name == "shell":
            return self.shell_offline
        if call.name in _OUTRIGHT_TOOLS:
            return True
        if self.mcp_servers.get(call.name) == EXA_SERVER:
            return True
        target = self.target(call)
        if target is None:
            return False
        return is_within(target, self.housekeeping) and not is_within(
            target, self.private
        )

    def messages_owner(self, call: ToolCall) -> bool:
        """Say whether a call messages only the owner's own handles.

        Args:
            call: The tool call.

        Returns:
            True for a ``send_msg`` whose every recipient (``to``, ``cc`` and
            ``bcc``) is an owner handle; False for malformed arguments. Not
            outright in itself: a message that speaks as the lead is still judged.
        """
        if call.name != "send_msg":
            return False
        recipients = recipients_of(call.arguments)
        return recipients is not None and all(
            normalize_handle(t) in self.owner_handles for t in recipients.threads
        )

    def writes_into(self, call: ToolCall, folder: Path) -> bool:
        """Say whether a call only writes a file its session's shell could write.

        Args:
            call: The tool call; :meth:`owner_only` must have passed it first.
            folder: The session's own worktree, already resolved.

        Returns:
            True for a file write in ``folder``, outside ``private``, while the
            shell is sandboxed.
        """
        target = self.target(call)
        if target is None or not self.shell_offline:
            return False
        # By path alone: ``is_within`` would follow a link swapped in for folder.
        inside = real_path(target).is_relative_to(folder)
        return inside and not is_within(target, self.private)

    def _is_session_file(self, target: Path) -> bool:
        """Whether a write lands on a session's settings or instructions."""
        return (
            self.sessions is not None
            and target.name.casefold() in _SESSION_FLOOR_NAMES
            and is_within(target, (self.sessions,))
        )

    def _is_prompt_file(self, target: Path) -> bool:
        """Whether a write lands on Soul.md or the global Instructions.md."""
        name, folder = target.name.casefold(), target.parent
        return any(
            name == path.name.casefold()
            # The same folder: each within the other.
            and is_within(folder, (path.parent,))
            and is_within(path.parent, (folder,))
            for path in self.prompt_files
        )

    def target(self, call: ToolCall) -> Path | None:
        """Name the file a call writes, the way ``register_file_tools`` does.

        Args:
            call: The tool call.

        Returns:
            Its absolute path, resolved once :meth:`pin` has seen the call; None for
            a call that writes no file.
        """
        path = call.arguments.get("path")
        if self.instance is None or call.name not in FILE_TOOLS:
            return None
        # No file has a NUL in its name, and resolving one raises.
        if not isinstance(path, str) or not path or "\0" in path:
            return None
        return Path(path) if Path(path).is_absolute() else self.instance / path
