"""The ``finish`` native tool, offered to temporary squad members only."""

from collections.abc import Callable

from chief.hooks.pretool import CURRENT_TURN
from chief.provider.base import ToolSpec
from chief.squads.finishing import Finishing
from chief.squads.text import SquadError
from chief.tools import (
    FilteredDispatcher,
    Tool,
    ToolContext,
    ToolDispatcher,
    ToolRegistry,
)

_SPEC = ToolSpec(
    name="finish",
    description=(
        "End your job and hand `result` to your squad's leader. Your open tasks are "
        "marked done with it, and you leave the squad for good: you are not woken "
        "again and make no further reply. Call it alone, once everything is done."
    ),
    parameters={
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "required": ["result"],
    },
)


class FinishScope(FilteredDispatcher):
    """Shows and runs ``finish`` only while its session may be offered it."""

    def __init__(self, inner: ToolDispatcher, offered: Callable[[], bool]) -> None:
        """Wrap a session's tools.

        Args:
            inner: The tools being filtered.
            offered: Whether the session is a temporary squad member now.
        """
        super().__init__(inner)
        self._offered = offered

    def allowed(self, name: str) -> bool:
        """Whether a tool is shown and runnable.

        Args:
            name: The tool's name.
        """
        return name != _SPEC.name or self._offered()


def register_finish_tool(registry: ToolRegistry, finishing: Finishing) -> None:
    """Register the ``finish`` tool; the one finishing is the calling session.

    Args:
        registry: Tool registry to add the tool to.
        finishing: Ends the session.
    """

    async def finish(context: ToolContext | None, result: str = "") -> str:
        if context is None:
            return "error: finish needs a session context"
        # The rest of a batch would still run, as a session that has left.
        if not _alone():
            return "error: call finish alone, after you have seen every other result"
        try:
            return await finishing.finish(context.thread_key, result)
        except SquadError as error:
            return f"error: {error}"

    registry.register(Tool(_SPEC, finish, wants_context=True))


def _alone() -> bool:
    """Whether the running call is the only one in its message."""
    turn = CURRENT_TURN.get()
    calls = (
        [m["tool_calls"] for m in turn.messages if m.get("tool_calls")] if turn else []
    )
    return not calls or len(calls[-1]) == 1
