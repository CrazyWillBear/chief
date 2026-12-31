"""Changing what chief runs on while no turn uses it, without a restart."""

import asyncio
import time
from collections.abc import Callable

from chief.restart.controller import RestartController


class NotQuietError(Exception):
    """Why :func:`between_turns` applied nothing."""


async def between_turns[T](
    restart: RestartController,
    apply: Callable[[], T],
    unsettled: Callable[[], bool] = lambda: False,
) -> T:
    """Apply a change at a moment when no turn, call or subagent is running.

    It waits for running subagents first, up to the restart's limit, while turns go on
    and no new subagent starts. Then new turns are held until the running ones are over
    and ``apply`` has run. A turn that does not end within the drain time stops the
    change, not the turn. A restart or an update goes before it.

    Don't await this inside a turn: it would wait for itself. One change at a time.

    Args:
        restart: Counts the turns and holds new ones.
        apply: Makes the change; it can't wait for anything.
        unsettled: Says whether an answered card's call is still to start.

    Returns:
        What ``apply`` returns; what it raises is raised.

    Raises:
        NotQuietError: If the moment did not come; nothing was applied.
    """
    _, for_subagents, for_turns = restart.waits_on()

    def subagents() -> str:
        return restart.waits_on()[0]

    def quiet() -> bool:
        return not (restart.busy() or unsettled() or subagents())

    restart.changing = True
    try:
        if not await _until(restart, lambda: not subagents(), for_subagents):
            raise NotQuietError(f"these subagents still run:\n{subagents()}")
        restart.door.clear()
        # Nothing waits between the last look and the change.
        if not await _until(restart, quiet, for_turns):
            raise NotQuietError(
                f"a turn or a call was still running after {for_turns:g} seconds"
            )
        return apply()
    finally:
        restart.changing = False
        restart.door.set()


async def _until(
    restart: RestartController, done: Callable[[], bool], limit: float
) -> bool:
    """Wait for something, up to a limit; False if it did not come."""
    cut = time.monotonic() + limit
    while True:
        if restart.leaving():
            raise NotQuietError("chief is restarting, updating or stopping")
        if done():
            return True
        if time.monotonic() >= cut:
            return False
        await asyncio.sleep(0.05)
