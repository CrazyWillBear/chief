"""One detached subagent: its state and its toolset (``finish`` included).

Subagents are ephemeral: no thread row, no persisted transcript, not
resumable across a restart. The lifecycle loop is ``chief.subagents.drive.drive``.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from chief.provider.base import ToolCall, ToolSpec, Usage
from chief.provider.markers import strip_tags
from chief.subagents import AgentDef
from chief.tools import ToolContext, ToolDispatcher

PROGRESS_CHARS = 500

FINISH_SPEC = ToolSpec(
    name="finish",
    description=(
        "End this subagent run and hand `result` to your parent. Required once "
        "you have messaged your parent; before that, your final reply is the "
        "result on its own."
    ),
    parameters={
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "required": ["result"],
    },
)


@dataclass
class SubagentRun:
    """A live subagent: addressable as ``id`` while it runs."""

    id: str
    parent_key: str
    parent_channel: str
    agent: AgentDef
    task: str
    messages: list[dict[str, Any]]
    # The permission groups its tool filters read at each call: its file's, then its
    # spawn's. A group's rename changes them in place.
    groups: Sequence[list[str]] = ()
    # Tools beyond its parent chat's that the owner approved on its spawn's card.
    granted: tuple[str, ...] = ()
    started: float = field(default_factory=time.monotonic)
    # Epoch seconds, as the page shows them.
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    # While it lives: "queued" for a turn slot, "working", or "asked" its parent.
    state: str = "queued"
    # How it ended: "finished", "failed", "timed_out", "cancelled", "budget" (spent)
    # or "squad" (stopped with it); None while it lives.
    outcome: str | None = None
    model: str | None = None  # the one its latest turn runs on
    effort: str | None = None  # what that turn asks for; None leaves it to the model
    lost_model: str | None = None  # what it names, once that was no longer there
    usage: Usage = field(default_factory=Usage)  # of every call, added up
    # Told after each change of the above, so a page showing the run can follow.
    changed: Callable[[], None] = lambda: None
    # Stamped user messages (see ``SubagentPool.deliver``), not bare text: a
    # message is stamped as it arrives, whenever the run gets to it.
    inbox: list[dict[str, Any]] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    messaged_parent: bool = False
    finished_result: str | None = None
    # Set while a ``spawn_agent(wait=true)`` caller is blocked on this run.
    waiter: "asyncio.Future[str] | None" = None
    cancelled_by: str | None = None  # None on a silent cancel (orphan cleanup)
    # Set once its ending is being reported: it can't be messaged or cancelled
    # any more, but stays in the pool until the report is saved.
    ending: bool = False
    # Model calls to skip the threshold check for, after a compaction failed.
    compact_backoff: int = 0
    # The last text said, once a compaction folded it away.
    folded_said: str | None = None

    def set_state(self, state: str) -> None:
        """Move to another living state, and say so."""
        self.state = state
        self.changed()

    def close(self, outcome: str) -> None:
        """Keep how the run ended; only the first ending counts."""
        if self.outcome is None:
            self.outcome, self.ended_at = outcome, time.time()
            self.changed()

    def adopt_history(self, history: list[dict[str, Any]]) -> None:
        """Put a compacted history in place of everything after the system prompt.

        The list is changed in place, as the running turn holds it.

        Args:
            history: The note, then what was kept.
        """
        said = self._said()
        self.messages[1:] = history
        if self._said() is None:
            self.folded_said = said

    def shed(self) -> None:
        """Drop the transcript of a run that is over, keeping what its row shows."""
        said = self.last_message()
        self.messages = [] if said is None else [{"role": "assistant", "content": said}]
        self.finished_result, self.inbox = None, []

    def tool_lists(self) -> list[str]:
        """Name the permission groups it works under, the spawn's before the file's."""
        lists = [names for names in self.groups if names]
        if not lists:
            return []
        # The spawn only narrows the file, so what both name is what counts.
        shared = [n for n in lists[-1] if all(n in names for names in lists)]
        return shared or list(lists[-1])

    def pending(self) -> bool:
        """Report whether a message is waiting (the loop's ``Injections``)."""
        return bool(self.inbox)

    async def take(self) -> list[dict[str, Any]]:
        """Drain the inbox of stamped user messages, appended as they are."""
        taken, self.inbox = self.inbox, []
        return taken

    def committed(self) -> None:
        """Do nothing: a run's inbox keeps no record to end."""

    def progress(self) -> str:
        """Return the last assistant text so far, cut short.

        This is the 'partial progress' in a kill or cancel notice.
        """
        return self._said() or "(none yet)"

    def last_message(self) -> str | None:
        """Return the result it finished with, else its last text, cut short."""
        if self.finished_result is not None:
            return _cut(strip_tags(self.finished_result))
        return self._said()

    def _said(self) -> str | None:
        # Read off the transcript, which the loop grows in place, so a run
        # killed mid-turn reports where it got to.
        said = (
            m["content"]
            for m in reversed(self.messages)
            if m["role"] == "assistant" and m.get("content")
        )
        text = next(said, None)
        return self.folded_said if text is None else _cut(text)

    def ended(self, how: str) -> str:
        """Build a kill/cancel notice body: what happened, the task, the progress.

        Args:
            how: What happened, e.g. ``"cancelled by owner"``.
        """
        return f"{how}.\ntask: {self.task}\nlast progress: {self.progress()}"


def _cut(text: str) -> str:
    return text if len(text) <= PROGRESS_CHARS else text[:PROGRESS_CHARS] + "…"


TASK_PREVIEW_CHARS = 60


def describe(run: SubagentRun, now: float) -> str:
    """Render one ``/tasks`` / ``action=list`` line for a live run.

    Args:
        run: The run to describe.
        now: Current ``time.monotonic()`` reading, to compute its age.
    """
    state = "running" if run.state == "working" else "idle"
    task = run.task
    if len(task) > TASK_PREVIEW_CHARS:
        task = task[:TASK_PREVIEW_CHARS] + "…"
    age = int(now - run.started)
    parent = run.parent_key
    return f"{run.id} [{run.agent.name}] parent={parent} {state} {age}s — {task}"


def describe_all(runs: list[SubagentRun]) -> str:
    """Render a line per run, or the empty-list answer.

    Args:
        runs: The runs to describe.
    """
    now = time.monotonic()
    return "\n".join(describe(r, now) for r in runs) or "no subagents running"


class RunTools:
    """The run's dispatcher: its filtered, gated tools plus ``finish``.

    ``finish`` never reaches the gate; it only marks the run done.
    """

    def __init__(self, inner: ToolDispatcher, run: SubagentRun) -> None:
        """Wrap a run's tools.

        Args:
            inner: The run's filtered, gated dispatcher.
            run: The run that ``finish`` marks done.
        """
        self._inner = inner
        self._run = run

    def specs(self) -> list[ToolSpec]:
        """List the inner tool specs plus ``finish``."""
        return [*self._inner.specs(), FINISH_SPEC]

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run a tool call, handling ``finish`` here and the rest via the inner one.

        Args:
            call: The tool call to run.
            context: Session context passed through to the inner dispatcher.

        Returns:
            The tool's result text.
        """
        if call.name == FINISH_SPEC.name:
            self._run.finished_result = str(call.arguments.get("result", ""))
            return "finished"
        return await self._inner.dispatch(call, context)
