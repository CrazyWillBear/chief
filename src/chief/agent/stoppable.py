"""A turn the owner can stop.

The turn's long steps (the model and tool loop, compaction, a wait for a slot)
each run in a task of their own, which a stop cancels. The task holding the turn
is never cancelled, so it records the stop, and the adapter's worker lives on.
"""

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from chief.persistence.stopping import STOP_DB_POLL, end_tasks

STOPPED_TEXT = "Stopped by the owner."


class Stopped(Exception):
    """The owner stopped the turn."""


class Stoppable:
    """One turn's stop: asked at any time, until the turn has its answer."""

    def __init__(self, handing_over: Callable[[], bool] = lambda: False) -> None:
        """Start with nothing asked.

        Args:
            handing_over: Whether the turn holds messages it has not stored yet;
                a stop waits for them, or they would be lost.
        """
        self.asked = False
        #: Names this turn to whoever asks for its stop.
        self.id = uuid4().hex
        #: Called once, as the stop is asked.
        self.on_stop: Callable[[], None] = lambda: None
        self._over = False
        self._handing_over = handing_over
        self._guarded = 0
        self._work: asyncio.Task[Any] | None = None
        self._cutting: asyncio.Task[None] | None = None

    async def run[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Run one step of the turn, which a stop ends at once.

        Args:
            work: The step.

        Returns:
            What the step returned.

        Raises:
            Stopped: A stop came before the step or cut it short.
        """
        if self.asked:
            work.close()
            raise Stopped
        task = self._work = asyncio.create_task(work)
        try:
            # ``wait`` so that a cancel of the caller is told apart from a stop.
            await asyncio.wait([task])
        except asyncio.CancelledError:
            await end_tasks([task])
            raise
        finally:
            self._work = None
        # A cut-off step may surface as another error than the cancel.
        if self.asked and (task.cancelled() or task.exception()):
            raise Stopped
        result: T = task.result()
        return result

    def check(self) -> None:
        """Give the turn up before it starts anything more.

        Raises:
            Stopped: A stop was asked.
        """
        if self.asked:
            raise Stopped

    async def allows(self, work: Coroutine[Any, Any, object]) -> bool:
        """Run a step and say whether it ran to its end; False if stopped."""
        try:
            await self.run(work)
        except Stopped:
            return False
        return True

    def finish(self, *, answered: bool) -> None:
        """End the time in which the turn can be stopped.

        Args:
            answered: Whether the turn got its answer anyway, so a stop that
                came too late changes nothing.

        Raises:
            Stopped: A stop was asked and the turn has no answer.
        """
        if self.asked and not answered:
            raise Stopped
        self._over, self.asked = True, False

    async def stop(self) -> bool:
        """Stop the turn and wait until its running step has ended.

        Returns:
            False when the turn already has its answer.
        """
        if self._over:
            return False
        if not self.asked:
            self.asked = True
            self.on_stop()
            if self._work is not None:
                self._cutting = asyncio.create_task(self._cut(self._work))
        # Shared: a second cancel would cut short the first one's clean-up.
        if self._cutting is not None:
            await asyncio.shield(self._cutting)
        return self.asked

    @contextmanager
    def guard(self) -> Iterator[None]:
        """Keep a stop from cancelling until the block is over."""
        self._guarded += 1
        try:
            yield
        finally:
            self._guarded -= 1

    async def _cut(self, work: asyncio.Task[Any]) -> None:
        """Cancel the running step, never while something would be lost by it."""
        while self._held() and not work.done():
            await asyncio.sleep(STOP_DB_POLL)  # this wait has no time limit
        await end_tasks([work], self._held)

    def _held(self) -> bool:
        """Whether a cancel would lose something right now."""
        return bool(self._guarded) or self._handing_over()
