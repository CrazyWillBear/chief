"""The squad_task tool: its arguments in, the board's replies or ``error:`` out."""

import pytest

from chief.provider.base import ToolCall
from chief.squads.task_tool import register_squad_task_tool
from chief.squads.tasks import TaskBoard
from chief.tools.registry import ToolContext, ToolRegistry
from tests.squads.test_board import LEAD, A, router
from tests.squads.test_service import manager, squads, told, woken
from tests.squads.test_tasks import site, task_store, tasks

__all__ = [
    "manager",
    "router",
    "site",
    "squads",
    "task_store",
    "tasks",
    "told",
    "woken",
]


@pytest.fixture
def registry(tasks: TaskBoard) -> ToolRegistry:
    registry = ToolRegistry()
    register_squad_task_tool(registry, tasks)
    return registry


async def call(registry: ToolRegistry, thread: str | None, **arguments: object) -> str:
    context = None if thread is None else ToolContext(thread, "web")
    return await registry.dispatch(
        ToolCall(id="1", name="squad_task", arguments=arguments), context
    )


async def test_the_tool_creates_then_lists_a_task(
    site: None, registry: ToolRegistry
) -> None:
    reply = await call(registry, LEAD, action="create", name="draft", assignees=["a"])
    assert reply == "#1 assigned to a; they're being woken now."
    assert await call(registry, LEAD, action="list") == "#1 [todo] draft (a)"


async def test_omitted_fields_stay_and_an_empty_list_clears_them(
    site: None, registry: ToolRegistry
) -> None:
    await call(registry, LEAD, action="create", name="draft", assignees=["a"])
    await call(registry, LEAD, action="update", number=1, name="sketch")
    assert await call(registry, LEAD, action="list", number=1) == "#1 [todo] sketch (a)"
    reply = await call(registry, LEAD, action="update", number=1, assignees=[])
    assert reply == "#1 is unassigned."


async def test_a_member_reports_its_progress_through_the_tool(
    site: None, registry: ToolRegistry
) -> None:
    await call(registry, LEAD, action="create", name="draft", assignees=["a"])
    reply = await call(
        registry, A, action="update", number=1, status="done", note="sketch"
    )
    assert reply == "#1 is now done."


@pytest.mark.parametrize("status", ["done", None])
async def test_the_old_result_field_is_refused_and_the_error_names_note(
    site: None, registry: ToolRegistry, status: str | None
) -> None:
    await call(registry, LEAD, action="create", name="draft", assignees=["a"])
    reply = await call(
        registry, A, action="update", number=1, status=status, result="sketch"
    )
    assert reply == "error: `result` is now `note`: nothing was changed; send it again"
    assert await call(registry, A, action="list") == "#1 [todo] draft (a)"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"action": "create", "name": "x", "depends_on": ["1"]}, "depends_on"),
        ({"action": "create", "name": "x", "assignees": [1]}, "assignees"),
        ({"action": "create", "name": "x", "assignees": {"a": 1}}, "assignees"),
        ({"action": "create", "name": "x", "assignees": "a"}, "assignees"),
        ({"action": "update", "number": "1", "status": "done"}, "number"),
        ({"action": "update", "status": "done"}, "needs `number`"),
        ({"action": "frobnicate"}, "unknown action"),
    ],
)
async def test_bad_arguments_come_back_as_errors(
    site: None, registry: ToolRegistry, arguments: dict[str, object], message: str
) -> None:
    reply = await call(registry, LEAD, **arguments)
    assert reply.startswith("error: ") and message in reply


async def test_waiting_is_sent_to_the_rules_and_refused(
    site: None, registry: ToolRegistry
) -> None:
    await call(registry, LEAD, action="create", name="draft")
    reply = await call(registry, LEAD, action="update", number=1, status="waiting")
    assert (
        reply
        == "error: only code sets waiting; set todo, in_progress, done or cancelled"
    )


async def test_a_member_creating_a_task_is_an_error(
    site: None, registry: ToolRegistry
) -> None:
    reply = await call(registry, A, action="create", name="extra")
    assert reply == "error: only the leader or the owner can create a task"


async def test_the_tool_needs_a_session(site: None, registry: ToolRegistry) -> None:
    reply = await call(registry, None, action="list")
    assert reply == "error: squad_task needs a session context"
