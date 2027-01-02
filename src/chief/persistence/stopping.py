"""Ending background tasks at a stop, without cutting one off in the database."""

import asyncio
import logging
from collections.abc import Callable, Collection
from typing import Any

from chief.persistence.db import in_database

logger = logging.getLogger(__name__)

# A stop cancels its tasks, re-cancelling each every STOP_STEP for at most
# STOP_LIMIT seconds: a task that swallows a cancel gets the next one. A task
# inside a database call is not cancelled; it is looked at again every
# STOP_DB_POLL, since that call ends in milliseconds.
STOP_LIMIT = 10.0
STOP_STEP = 1.0
STOP_DB_POLL = 0.02


async def end_tasks(
    tasks: Collection[asyncio.Task[Any]], held: Callable[[], object] = lambda: False
) -> None:
    """Cancel tasks and wait for them to end, for at most ``STOP_LIMIT``.

    A task inside a database call is cancelled once it leaves the call, and none
    while ``held``. One still running at the limit is logged and left.

    Args:
        tasks: The tasks. A task its owner removes meanwhile is no longer waited for.
        held: Asked before every cancel; while true, no task is cancelled.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STOP_LIMIT
    # Per task, so one in the database doesn't have the others' clean-up cut short.
    cancel_at: dict[asyncio.Task[Any], float] = {}
    while running := [task for task in tasks if not task.done()]:
        now = loop.time()
        busy = False
        for task in running:
            # Cancelling inside a database call can leave its read lock behind, which
            # locks out the next boot, or a connection that hangs the loop at exit.
            if in_database(task) or held():
                busy = True
            elif now >= cancel_at.get(task, now):
                task.cancel()
                cancel_at[task] = now + STOP_STEP
        await asyncio.wait(running, timeout=STOP_DB_POLL if busy else STOP_STEP)
        if loop.time() >= deadline:
            break
    if left := [task for task in tasks if not task.done()]:
        names = ", ".join(sorted(repr(task.get_coro()) for task in left))
        logger.error("still running at stop: %s", names)


async def finish_tasks(tasks: Collection[asyncio.Task[Any]]) -> None:
    """Wait for tasks to end by themselves, for at most ``STOP_LIMIT``, then end them.

    Args:
        tasks: The tasks.
    """
    if tasks:
        await asyncio.wait(tasks, timeout=STOP_LIMIT)
    await end_tasks(tasks)
