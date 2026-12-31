"""The ``squad_task`` native tool: a session's squad task board, read and changed."""

from typing import TypeGuard

from chief.agent.tool_names import SQUAD_TASK
from chief.provider.base import ToolSpec
from chief.squads.task_notes import NOTE_CHARS, RESULT_CHARS
from chief.squads.task_rules import TaskChange
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name=SQUAD_TASK,
    description=(
        "Your squad's task board, which is optional: use it when work has steps "
        "that depend on each other. `list` shows the board, or one task with "
        "`number`. The leader or the owner `create`s and `update`s tasks: any "
        "field, and `status` (todo, in_progress, done or cancelled). An assignee "
        "may only `update` its own task: to in_progress or done, or to add a `note`. "
        "A note says how the work is going and wakes nobody; done needs one saying "
        "what the task ended with, which wakes the leader. Omitted fields stay "
        "as they are; an empty `assignees` or `depends_on` clears it. Assigning "
        "means go: assignees are woken at once. Dependencies delay the "
        "go: a task waits until everything it depends on is done, then its assignees "
        "are woken. Nobody sets waiting by hand."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "create", "update"]},
            "number": {"type": "integer", "description": "the task's number"},
            "name": {"type": "string"},
            "description": {
                "type": "string",
                "description": "what the task is, for its assignees",
            },
            "depends_on": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "numbers of the tasks that must be done first",
            },
            "assignees": {
                "type": "array",
                "items": {"type": "string"},
                "description": "session names or thread keys",
            },
            "status": {
                "type": "string",
                "enum": ["todo", "in_progress", "done", "cancelled"],
            },
            "note": {
                "type": "string",
                "description": (
                    f"a note to add, at most {NOTE_CHARS} characters; with status "
                    f"done, what the task ended with, at most {RESULT_CHARS:,}"
                ),
            },
        },
        "required": ["action"],
    },
)


def register_squad_task_tool(registry: ToolRegistry, tasks: TaskBoard) -> None:
    """Register the ``squad_task`` tool; the caller is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        tasks: The board the tool reads and changes.
    """

    async def squad_task(
        context: ToolContext | None,
        action: str,
        number: int | None = None,
        name: str | None = None,
        description: str | None = None,
        depends_on: list[int] | None = None,
        assignees: list[str] | None = None,
        status: str | None = None,
        note: str | None = None,
        result: str | None = None,
        task_name: str | None = None,
        task_description: str | None = None,
        task_notes: str | None = None,
    ) -> str:
        if context is None:
            return "error: squad_task needs a session context"
        try:
            # Its name in v0.26.0, which a chat's history may still show the model.
            if result is not None:
                raise SquadError(
                    "`result` is now `note`: nothing was changed; send it again"
                )
            number = task_number(number)
            if action == "list":
                return await tasks.listing(context.thread_key, number)
            change = TaskChange(
                name=name,
                description=description,
                status=status,
                note=note,
                depends_on=numbers(depends_on),
                assignees=names(assignees),
                task_name=task_name,
                task_description=task_description,
                task_notes=task_notes,
            )
            if action == "create":
                return await tasks.create(context.thread_key, change)
            if action == "update":
                if number is None:
                    raise SquadError("update needs `number`, the task to change")
                return await tasks.update(context.thread_key, number, change)
            raise SquadError(f"unknown action {action!r}; use list, create or update")
        except SquadError as error:
            return f"error: {error}"

    registry.register(Tool(_SPEC, squad_task, wants_context=True))


def _is_number(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def task_number(value: object) -> int | None:
    """A task number from a caller's value; None means no number was given.

    Raises:
        SquadError: If the value is given but is not a number.
    """
    if value is None:
        return None
    if not _is_number(value):
        raise SquadError("number must be a task number, such as 3")
    return value


def numbers(values: list[int] | None) -> tuple[int, ...] | None:
    """Task numbers from the tool's list; None leaves the field unchanged."""
    if values is None:
        return None
    if not all(_is_number(value) for value in values):
        raise SquadError("depends_on takes task numbers, such as [1, 2]")
    return tuple(values)


def names(values: list[str] | None) -> tuple[str, ...] | None:
    """Session names from the tool's list; None leaves the field unchanged.

    Raises:
        SquadError: If the value is not a list of names; a dict or a string would
            otherwise be read by its keys or characters.
    """
    if values is None:
        return None
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise SquadError('assignees takes session names, such as ["a", "b"]')
    return tuple(values)
