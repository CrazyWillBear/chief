"""SubagentPool: the live subagent runs — spawn, message, list, cancel.

Every subagent→parent message (a question, the result, a kill, a timeout)
goes through :meth:`report_to_parent`, so a parent blocked in
``spawn_agent(wait=true)`` is interrupted by the first of them and every other
one arrives as an ordinary peer message (saved, then read by the parent).
Subagent turns take their own semaphore, apart from the session cap, so a
fan-out can't starve the owner's threads.
"""

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from chief.agent.prompt import INSTRUCTIONS_INTRO, render_section
from chief.agent.timestamps import user_message
from chief.audit import AuditLog
from chief.peers.envelope import PeerMessage, new_id, render, subagent_label
from chief.persistence.stopping import end_tasks
from chief.subagents import PREAMBLE, AgentDef
from chief.subagents.drive import RunDeps, drive
from chief.subagents.run import RunTools, SubagentRun, describe_all
from chief.subagents.tool_filter import FilteredTools, ToolFilter
from chief.tools import ToolDispatcher

# Ended runs a chat's list keeps, the newest by when they ended.
ENDED_LISTED = 50

# (parent thread, parent channel, run id, tools the owner granted beyond the chat's)
# -> the run's gated tool dispatcher.
SubagentToolsFactory = Callable[[str, str, str, tuple[str, ...]], ToolDispatcher]
# (message, channel, rendered text): save it for the parent, then wake it.
DeliverToSession = Callable[[PeerMessage, str, str], Awaitable[None]]


def _system_message(agent: AgentDef, instructions: str) -> str:
    """Compose a subagent's system message: preamble, instructions, its prompt."""
    # No Soul and no session instructions: a subagent works for its parent, not
    # as the owner's persona.
    parts = [PREAMBLE]
    text = instructions.strip()
    if text:
        parts.append(render_section("instructions", INSTRUCTIONS_INTRO, text))
    parts.append(agent.system_prompt)
    return "\n\n".join(parts)


def new_run_id(parent_key: str) -> str:
    """Make a subagent address, ``sub:<parent>:<6 hex>``.

    Args:
        parent_key: Thread key of the parent.
    """
    return f"sub:{parent_key}:{secrets.token_hex(3)}"


def _interrupt_text(run_id: str, question: str) -> str:
    """Build what a ``wait=true`` spawn returns when its subagent asks something.

    Args:
        run_id: Address of the asking subagent.
        question: The subagent's question.
    """
    return (
        f"subagent {run_id} asks: {question} — still running, reply with "
        f"send_msg(to={run_id})"
    )


class SubagentPool:
    """Owns every live run and the tasks driving them."""

    def __init__(
        self,
        deps: RunDeps,
        tools_factory: SubagentToolsFactory,
        deliver: DeliverToSession,
        audit: AuditLog,
        idle_timeout: float,
        instructions_reader: Callable[[], str],
        *,
        restarting: Callable[[], bool] = lambda: False,
    ) -> None:
        """Create an empty pool.

        Args:
            deps: Dependencies shared by every run.
            tools_factory: Builds a run's gated tool dispatcher.
            deliver: Saves a message for a parent session and wakes it.
            audit: Audit log for cancellations.
            idle_timeout: Seconds a run may sit idle before it is killed; may
                be retuned later.
            instructions_reader: Returns the owner's global Instructions text,
                read fresh at each spawn; blank gives no section.
            restarting: True while a restart waits for running subagents; a
                spawn is then refused, so the wait can end.
        """
        self._deps = deps
        self._tools_factory = tools_factory
        self._deliver = deliver
        self._audit = audit
        self.idle_timeout = idle_timeout
        self._read_instructions = instructions_reader
        self._restarting = restarting
        self._runs: dict[str, SubagentRun] = {}
        # What a chat's page lists, in start order: the live runs, and the ended
        # ones (see ``trim``) until the owner's next message there.
        self._listed: dict[str, SubagentRun] = {}
        self._on_update: Callable[[str], None] = lambda parent_key: None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._on_change: Callable[[str], None] = lambda parent_key: None
        self._asking: Callable[[], set[str]] = set

    def set_asking(self, asking: Callable[[], set[str]]) -> None:
        """Set what names the runs that have an open approval card.

        Such a run stays listed, and is not stopped for being idle.

        Late-bound like the rest: the cards are built apart from the pool.

        Args:
            asking: Gives the ids of those runs.
        """
        self._asking = asking

    def set_on_change(self, callback: Callable[[str], None]) -> None:
        """Set the callback run when a run starts or is gone for good.

        Late-bound like the manager's hooks: the status page is built after the
        pool.

        Args:
            callback: Called with the parent thread key of the run that changed.
        """
        self._on_change = callback

    def set_on_update(self, callback: Callable[[str], None]) -> None:
        """Set the callback run when anything a listed run shows has changed.

        Args:
            callback: Called with the parent thread key of the run.
        """
        self._on_update = callback

    def listed(self, parent: str) -> list[SubagentRun]:
        """List a chat's runs, ended ones too, in the order they started.

        Args:
            parent: Thread key.
        """
        return [r for r in self._listed.values() if r.parent_key == parent]

    def forget_ended(self, parent: str) -> None:
        """Take a chat's ended runs off its list.

        Args:
            parent: Thread key.
        """
        self._unlist([r for r in self.listed(parent) if r.outcome is not None])

    def trim(self, parent: str) -> None:
        """Take a chat's oldest ended runs off its list, past ``ENDED_LISTED``.

        A run with an open card stays, and is not counted.

        Args:
            parent: Thread key.
        """
        asking = self._asking()
        ended = sorted(
            (
                r
                for r in self.listed(parent)
                if r.ended_at is not None and r.id not in asking
            ),
            key=lambda r: r.ended_at or 0,
        )
        self._unlist(ended[: max(len(ended) - ENDED_LISTED, 0)])

    def _unlist(self, runs: list[SubagentRun]) -> None:
        for run in runs:
            del self._listed[run.id]
        if runs:
            self._on_update(runs[0].parent_key)

    async def spawn(
        self,
        parent_key: str,
        parent_channel: str,
        agent: AgentDef,
        task: str,
        wait: bool = False,
        admits: Sequence[ToolFilter] = (),
        groups: Sequence[list[str]] = (),
        granted: tuple[str, ...] = (),
    ) -> str:
        """Start a subagent run.

        Args:
            parent_key: Thread key of the parent.
            parent_channel: Channel of the parent thread.
            agent: Definition of the subagent to run.
            task: The task handed to it.
            wait: Block for the outcome instead of returning at once.
            admits: The tool filter layers (the agent file's, then the
                spawn's); none admits every tool.
            groups: The permission groups those layers read, which
                :meth:`rename_group` changes in place.
            granted: Tools beyond the parent chat's that the owner approved for
                this run.

        Returns:
            A spawn notice at once or, with ``wait``, the run's result, or
            early its first question (after which it carries on async). While
            a restart waits, an error instead: no run starts.
        """
        if self._restarting():
            return (
                "error: a restart is waiting or an update is going in, so no new "
                "subagent starts until it is over. Do the task yourself or leave it "
                "until then. If the owner wants the restart right away, call restart "
                "with now=true."
            )
        run = SubagentRun(
            id=new_run_id(parent_key),
            parent_key=parent_key,
            parent_channel=parent_channel,
            agent=agent,
            task=task,
            messages=[
                {
                    "role": "system",
                    "content": _system_message(agent, self._read_instructions()),
                },
                user_message(task, sender="agent"),
            ],
            groups=groups,
            granted=granted,
            changed=lambda: self._on_update(parent_key),
        )
        gated = self._tools_factory(parent_key, parent_channel, run.id, granted)
        tools = RunTools(FilteredTools(gated, admits, subagent=True), run)
        waiter: asyncio.Future[str] | None = None
        if wait:
            waiter = asyncio.get_running_loop().create_future()
            run.waiter = waiter
        self._runs[run.id] = self._listed[run.id] = run
        self._on_change(parent_key)
        job = asyncio.get_running_loop().create_task(
            drive(
                run,
                tools,
                self._deps,
                self._result,
                lambda: self.idle_timeout,
                lambda: run.id in self._asking(),
            )
        )
        self._tasks[run.id] = job
        job.add_done_callback(lambda _t: self._forget(run.id))
        if waiter is None:
            return (
                f"spawned {run.id} ({agent.name}) — its result will arrive as a message"
            )
        return await waiter

    def get(self, run_id: str) -> SubagentRun | None:
        """Return the live run with this id, or None (also once it is ending)."""
        run = self._runs.get(run_id)
        return None if run is None or run.ending else run

    def live(
        self, parent: str | None = None, *, ending: bool = False
    ) -> list[SubagentRun]:
        """List live runs, oldest first.

        Args:
            parent: Thread key; only its children are listed when given.
            ending: Also list runs that are over but whose report is not saved yet.
        """
        return [
            r
            for r in self._runs.values()
            if parent in (None, r.parent_key) and (ending or not r.ending)
        ]

    def describe(self, parent: str | None = None) -> str:
        """Render the ``/tasks`` / ``action=list`` listing of :meth:`live`.

        Args:
            parent: Thread key; only its children are listed when given.
        """
        return describe_all(self.live(parent))

    def using(self, group: str) -> list[str]:
        """Name each live run that has a permission group, and the chat it is in.

        Args:
            group: The group's name.
        """
        return [
            f"{run.agent.name} (running in {run.parent_key})"
            for run in self.live()
            if any(group in names for names in run.groups)
        ]

    def rename_group(self, old: str, new: str) -> None:
        """Have every run that has a permission group know it by its new name.

        Args:
            old: The group's name until now.
            new: Its name from now on.
        """
        chats = set()
        for run in self._listed.values():
            for names in run.groups:
                if old in names:
                    names[:] = [new if name == old else name for name in names]
                    chats.add(run.parent_key)
        for parent_key in chats:
            self._on_update(parent_key)

    def deliver(self, run_id: str, text: str) -> None:
        """Hand a message to a run, stamped now as it arrives.

        The run drains it at its next tool step, or wakes if idle.

        Args:
            run_id: Address of the run; an unknown id is ignored.
            text: The message text.
        """
        run = self.get(run_id)
        if run is not None:
            run.inbox.append(user_message(text, sender="agent", injected=True))
            run.wake.set()

    async def report_to_parent(
        self, run_id: str, message: PeerMessage, warning: str | None
    ) -> None:
        """Pass a run's own ``send_msg`` (a question) on to its parent.

        Args:
            run_id: Address of the sending run; an unknown id is ignored.
            message: The message to forward.
            warning: Warning to render with it, if any.
        """
        run = self._runs.get(run_id)
        if run is None:
            return
        run.messaged_parent = True
        if self._interrupt(run, _interrupt_text(run.id, message.text)):
            return
        rendered = render(message, subagent_label(run.id, run.agent.name), warning)
        await self._deliver(message, run.parent_channel, rendered)

    async def cancel(self, run_id: str, by: str) -> bool:
        """Cancel a run and wait for it to wind down.

        The parent is told ``cancelled by <by>``.

        Args:
            run_id: Address of the run.
            by: Who cancelled it.

        Returns:
            False when no such run is live, else True.
        """
        job = self._tasks.get(run_id)
        run = self.get(run_id)
        if job is None or run is None:
            return False
        run.cancelled_by = by
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        return True

    def cancel_children(self, parent_key: str) -> None:
        """Silently cancel a wiped parent's runs (orphans have no one to tell).

        Its list is emptied too.

        Args:
            parent_key: Thread key of the wiped parent.
        """
        for run in self.live(parent_key, ending=True):
            self._audit.record(
                "subagent_cancelled",
                id=run.id,
                parent=parent_key,
                reason="parent wiped",
            )
            self._tasks[run.id].cancel()
        self._unlist(self.listed(parent_key))

    def snapshot_for_restart(self) -> list[dict[str, Any]]:
        """Build one notice per live run, for each parent to hear after a reboot."""
        return [
            {
                "parent_key": run.parent_key,
                "parent_channel": run.parent_channel,
                "text": render(
                    PeerMessage(
                        new_id(), run.id, run.parent_key, run.ended("killed by restart")
                    ),
                    subagent_label(run.id, run.agent.name),
                ),
            }
            for run in self._runs.values()
        ]

    async def aclose(self) -> None:
        """Silently cancel every run (daemon shutdown)."""
        await end_tasks(list(self._tasks.values()))

    async def _result(self, run: SubagentRun, text: str) -> None:
        """A run's ending (result, kill, timeout, failure) to its parent."""
        # No longer live, so a cancel can't kill the save below; kept in ``_runs``
        # until ``_forget``, so a restart mid-save still tells the parent.
        run.ending = True
        if self._interrupt(run, text):
            return
        message = PeerMessage(new_id(), run.id, run.parent_key, text)
        rendered = render(message, subagent_label(run.id, run.agent.name))
        await self._deliver(message, run.parent_channel, rendered)

    @staticmethod
    def _interrupt(run: SubagentRun, text: str) -> bool:
        """Hand ``text`` to a parent blocked in ``wait=true``, if there is one."""
        # That unblocks it for good; later messages arrive as ordinary messages.
        waiter, run.waiter = run.waiter, None
        if waiter is None or waiter.done():
            return False
        waiter.set_result(text)
        return True

    def _forget(self, run_id: str) -> None:
        run = self._runs.pop(run_id, None)
        self._tasks.pop(run_id, None)
        if run is not None:
            run.close("cancelled")  # cut off before its loop could say how
            # Only now: until here a restart's notice reads the transcript.
            run.shed()
            self.trim(run.parent_key)
            self._on_change(run.parent_key)
