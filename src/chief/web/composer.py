"""What the message box shows of a chat, sent live to the owner's page only.

Two frames go to the pages watching a chat, when it is opened and then only when
they differ from the last sent: ``composer`` (its model, effort and room) and
``subagents`` (the runs working for it). Neither ever goes to the chat itself.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.approvals import ApprovalBroker
from chief.autocompact_command import limit_text
from chief.budget import BudgetState
from chief.hub import Frame, ObserverHub
from chief.model_settings import ModelSettings, profile_fields
from chief.persistence.stopping import finish_tasks
from chief.subagents.pool import SubagentPool
from chief.subagents.run import SubagentRun
from chief.web.json_routes import Body, answering, string

NO_SUCH_RUN = "no running subagent of this chat has that id"

logger = logging.getLogger(__name__)


class Composer:
    """Reads what a chat's message box shows, and sends it when it changes."""

    def __init__(
        self,
        hub: ObserverHub,
        manager: SessionManager,
        pool: SubagentPool,
        approvals: ApprovalBroker,
        models: ModelSettings,
    ) -> None:
        """Bind to what the frames are read from.

        Args:
            hub: Says which chats are watched, and sends to their watchers.
            manager: The chats, their sessions and the live defaults.
            pool: Each chat's subagents.
            approvals: The open cards, which say whose call waits for an OK.
            models: The models there are, and the effort each runs on.
        """
        self._hub = hub
        self._manager = manager
        self._pool = pool
        self._approvals = approvals
        self._models = models
        # The last frame sent for each (chat, type): every watcher is at it.
        self._sent: dict[tuple[str, str], Frame] = {}
        # Held across a read and its send, so an older read is never sent last.
        self._lock = asyncio.Lock()
        self._due = False  # a re-check is queued that has not started reading
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def idle(self) -> bool:
        """Whether nothing is being read or waits to be."""
        return not self._tasks

    def changed(self) -> None:
        """Re-check every watched chat's composer, from a sync callback."""
        # Every chat's, as one chat's turn can spend the budget of all of them.
        if not self._due and self._hub.watched():
            self._due = True
            self._spawn(self._refresh())

    def opened(self, thread: str, queue: asyncio.Queue[Frame]) -> None:
        """Give a page that has just opened a chat both frames.

        The composer's follows from a task, so a slow read holds up no stream.

        Args:
            thread: The chat.
            queue: The page's frames, already listening.
        """
        self._give(self._subagents(thread), queue)
        self._spawn(self._open(thread, queue))

    def subagents_changed(self, thread: str) -> None:
        """Send a chat's subagents again if they show differently now.

        Args:
            thread: The parent chat.
        """
        if self._hub.is_watched(thread):
            self._send(self._subagents(thread))

    async def aclose(self) -> None:
        """Refuse new reads, and wait for the ones already started."""
        self._closed = True
        await finish_tasks(self._tasks)

    def routes(self) -> list[Route]:
        """Build ``GET /context`` and ``POST /subagents/cancel``.

        The first takes ``thread`` and answers what fills its context; the
        second takes ``thread`` and ``id``.
        """

        async def cancel(body: Body) -> Response:
            thread, run_id = string(body, "thread"), string(body, "id")
            run = self._pool.get(run_id)
            if (
                run is None
                or run.parent_key != thread
                or not await self._pool.cancel(run_id, by="owner")
            ):
                return PlainTextResponse(NO_SUCH_RUN, status_code=404)
            return PlainTextResponse("")

        return [
            Route("/context", self._context),
            Route("/subagents/cancel", answering(cancel), methods=["POST"]),
        ]

    async def _context(self, request: Request) -> Response:
        """Measure a chat's parts, as its popup opens."""
        thread = request.query_params.get("thread", "")
        session = await self._session(thread)
        parts = await session.context_split() if session else None
        return JSONResponse({"parts": parts})

    async def _session(self, thread: str) -> Session | None:
        """The session to measure: none for a chat that is new or finished."""
        # A finished chat shows what its file says, and measuring would build one.
        if thread in await self._manager.squads.finished():
            return None
        return await self._manager.existing(thread)

    def _spawn(self, update: Coroutine[Any, Any, None]) -> None:
        if self._closed:
            update.close()
            return
        task = asyncio.get_running_loop().create_task(update)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _send(self, frame: Frame) -> bool:
        """Send a frame to its chat's watchers, unless it is the last one sent."""
        key = (frame["thread"], frame["type"])
        if self._sent.get(key) == frame:
            return False
        self._sent[key] = frame
        self._hub.to_watchers(frame["thread"], frame)
        return True

    def _give(self, frame: Frame, queue: asyncio.Queue[Frame]) -> None:
        # A frame that changed goes to every watcher, this one included.
        if not self._send(frame):
            queue.put_nowait(frame)

    async def _open(self, thread: str, queue: asyncio.Queue[Frame]) -> None:
        async with self._lock:
            if (frame := await self._composer(thread)) is not None:
                self._give(frame, queue)

    async def _refresh(self) -> None:
        async with self._lock:
            self._due = False
            for thread in self._hub.watched():
                if (frame := await self._composer(thread)) is not None:
                    self._send(frame)

    async def _composer(self, thread: str) -> Frame | None:
        """Read a chat's composer frame; None when it could not be read."""
        try:
            return await self._read_composer(thread)
        except Exception:
            # The stream and the other chats go on without this one.
            logger.exception("could not read the message box of %s", thread)
            return None

    async def _read_composer(self, thread: str) -> Frame:
        manager = self._manager
        finished = thread in await manager.squads.finished()
        session = await self._session(thread)
        own, chosen, effort, profile = self._models.chat(thread, session)
        inherited = manager.defaults.inherited_model(profile)
        running: str | None = chosen
        status = None
        if session is not None:
            running, status = await session.turn_model()
        # A downgraded turn is not on the chat's profile.
        level, source = self._models.effort(
            effort, running or chosen, profile if running in (None, chosen) else None
        )
        room = await session.room() if session else None
        names = {*self._models.names, inherited, chosen}
        fitting = await session.fitting(names) if session else names
        models = [
            {
                "name": name,
                "effort": self._models.takes_effort(name),
                "fits": name in fitting,
            }
            for name in sorted(names)
        ]
        limit = manager.files.autocompact(thread)
        return {
            **profile_fields(manager.defaults, profile),
            "autocompact": None if limit is None else limit_text(limit),
            "type": "composer",
            "thread": thread,
            "model": own,
            "default_model": inherited,
            "running": running,
            "spent": status is not None and status.state is BudgetState.EXHAUSTED,
            "effort": effort,
            "effort_now": level,
            "effort_source": source,
            "effort_sent": self._models.takes_effort(running or chosen),
            "models": models,
            "room": {"used": room.used, "limit": room.limit} if room else None,
            "finished": finished,
        }

    def _subagents(self, thread: str) -> Frame:
        """The chat's ``subagents`` frame."""
        # A held card is its leader's to decide, so the owner's OK is not asked.
        asking = {c.subagent for c in self._approvals.open_cards() if not c.held}
        rows = [self._row(r, r.id in asking) for r in self._pool.listed(thread)]
        return {"type": "subagents", "thread": thread, "subagents": rows}

    def _row(self, run: SubagentRun, asking: bool) -> dict[str, Any]:
        effort = None
        if run.model and self._models.takes_effort(run.model):
            effort = self._models.effort(run.effort, run.model)[0]
        return {
            "id": run.id,
            "name": run.agent.name,
            "task": run.task,
            "status": "needs_ok" if asking else run.outcome or run.state,
            "outcome": run.outcome,
            "started": run.started_at,
            "ended": run.ended_at,
            "model": run.model,
            "effort": effort,
            "groups": run.tool_lists(),
            # Neither its file nor its spawn names what it may use.
            "same_as_chat": not (run.tool_lists() or run.agent.tools),
            "last_message": run.last_message(),
            "tokens": run.usage.prompt_tokens + run.usage.completion_tokens,
            "cost": run.usage.cost,
        }
