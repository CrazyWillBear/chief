"""``/rollback`` and the ``rollback`` tool over the instance history."""

from chief.adapters.base import Message
from chief.commands import CommandHandler
from chief.instance_git import InstanceHistory
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolRegistry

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


async def _recent(history: InstanceHistory) -> str:
    lines = await history.recent()
    return "\n".join(["recent turns:", *lines]) if lines else "no instance history"


def rollback_command(history: InstanceHistory) -> CommandHandler:
    """Build ``/rollback [<sha> [<path>]]``.

    Args:
        history: The instance history it reads and restores.

    Returns:
        The command handler.
    """

    async def rollback(args: str, message: Message) -> str:
        if not args:
            return await _recent(history)
        commit, _, path = args.partition(" ")
        return await history.rollback(commit, path.strip() or None)

    return rollback


def register_rollback_tool(registry: ToolRegistry, history: InstanceHistory) -> None:
    """Register ``rollback``.

    Args:
        registry: The registry to add the tool to.
        history: The instance history it reads and restores.
    """

    async def rollback(turn: str | None = None, path: str | None = None) -> str:
        if not turn:
            return await _recent(history)
        return await history.rollback(turn, path or None)

    registry.register(Tool(_SPEC, rollback))
