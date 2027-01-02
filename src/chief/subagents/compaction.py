"""A subagent run's transcript through the chats' compaction.

The run's system prompt leads its transcript and stays as it is; what follows is
folded as :mod:`chief.agent.compaction` does it for a run.
"""

import logging
from collections.abc import Callable
from typing import Any

from chief.agent.compaction import BACKOFF, Compactor
from chief.agent.compaction_note import CompactionError
from chief.agent.context_parts import static_overhead
from chief.agent.model_call import OnUsage
from chief.subagents.run import SubagentRun
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)


async def shorten_run(
    messages: list[dict[str, Any]],
    start: int,
    *,
    compactor: Compactor,
    run: SubagentRun,
    model: str,
    tools: ToolDispatcher,
    own_limit: Callable[[], int | float | None],
    on_usage: OnUsage,
    refused: bool = False,
) -> int | None:
    """Compact a run's transcript, between model calls or after a refusal.

    A failure is only logged, and leaves the transcript whole.

    Args:
        messages: The run's transcript, its system prompt first.
        start: Index of the message that started the turn.
        compactor: The chats' compactor.
        run: The run, whose transcript ``messages`` is.
        model: The model the turn runs on, which writes the note.
        tools: The run's tools.
        own_limit: Returns the limit of the run's profile, None for the default's.
        on_usage: Sees each model call the note takes.
        refused: A model refused the transcript as too long, so compact it
            whatever its limit.

    Returns:
        Where the turn starts now, or None when nothing was shortened.
    """
    if not refused and run.compact_backoff:
        run.compact_backoff -= 1
        return None
    system = messages[0]["content"]
    specs = tools.specs()
    try:
        compacted = await compactor.compact(
            messages[1:],
            system=system,
            model=model,
            force=refused,
            overhead=static_overhead(system, specs),
            tools=specs,
            on_usage=on_usage,
            own_limit=own_limit(),
            keep_steps=True,
        )
    except CompactionError as error:
        run.compact_backoff = BACKOFF
        logger.warning("compaction of %s failed: %s", run.id, error)
        return None
    if compacted is None:
        return None
    opening, from_end = messages[start], len(messages) - start
    run.adopt_history(compacted.messages)
    # A request is kept as it is; anything else the turn starts on is in the
    # kept tail, as far from the end as it was.
    return next(
        (i for i, m in enumerate(messages) if m is opening),
        max(1, len(messages) - from_end),
    )
