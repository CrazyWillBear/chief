"""``/rollback`` and the ``rollback`` tool over the instance history."""

from chief.adapters.base import Message
from chief.commands import CommandHandler
from chief.instance_git import InstanceHistory
from chief.permissions import ReadsAll
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="rollback",
    description=(
        "Restore one instance file, or the whole instance, to before a turn's "
        "commit. With no turn, list the recent turns and their commits."
    ),
    parameters={
        "type": "object",
        "properties": {
            "turn": {"type": "string", "description": "The turn's commit sha."},
            "path": {
                "type": "string",
                "description": "Instance-relative file; all of it when omitted.",
            },
        },
    },
)


async def _recent(history: InstanceHistory, reads_all: ReadsAll, thread: str) -> str:
    if not await reads_all(thread):
        lines = await history.recent(thread=thread)
        head = "this chat's recent turns:"
        return "\n".join([head, *lines]) if lines else "no turns of this chat's own"
    lines = await history.recent()
    return "\n".join(["recent turns:", *lines]) if lines else "no instance history"


def rollback_command(history: InstanceHistory, reads_all: ReadsAll) -> CommandHandler:
    """Build ``/rollback [<sha> [<path>]]``.

    Args:
        history: The instance history it reads and restores.
        reads_all: Whether a thread may be shown the other chats' turns.

    Returns:
        The command handler.
    """

    async def rollback(args: str, message: Message) -> str:
        if not args:
            return await _recent(history, reads_all, message.thread_key)
        commit, _, path = args.partition(" ")
        return await history.rollback(commit, path.strip() or None)

    return rollback


def register_rollback_tool(
    registry: ToolRegistry, history: InstanceHistory, reads_all: ReadsAll
) -> None:
    """Register ``rollback``.

    Args:
        registry: The registry to add the tool to.
        history: The instance history it reads and restores.
        reads_all: Whether a thread may be shown the other chats' turns.
    """

    async def rollback(
        turn: str | None = None,
        path: str | None = None,
        context: ToolContext | None = None,
    ) -> str:
        if not turn:
            thread = "" if context is None else context.thread_key
            return await _recent(history, reads_all, thread)
        return await history.rollback(turn, path or None)

    registry.register(Tool(_SPEC, rollback, wants_context=True))
