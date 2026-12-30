"""A private line from one shell to the daemon, for what the walls hide from it.

The shell is started with one end of a connected socket pair as an open file. Whoever
asks over it is known by the end the daemon holds, never by what the question says,
and no other shell can open it. It needs no network and no path in the file system.

One question or answer is one line of JSON. An answer repeats the question's ``id``,
since a program that was killed may have left its answer behind for the next to read.
Programs in one shell share the line, so each holds the lock file while it asks.
"""

import asyncio
import contextlib
import json
import logging
import os
import socket
import tempfile
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

#: The file number of the shell's end, and the path of the lock file.
LINE_ENV = "CHIEF_LINE"
LOCK_ENV = "CHIEF_LINE_LOCK"
#: The longest question taken; a longer one closes the line.
ASK_LIMIT = 1 << 16

#: Answers one question from the shell with the key given first.
Answer = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]


class Line:
    """One shell's line: its end to pass on, and the task answering on ours."""

    def __init__(self, shell: object, answer: Answer) -> None:
        """Open the line; nothing is answered until :meth:`serve`.

        Args:
            shell: The shell's key, handed to ``answer`` with every question.
            answer: Answers a question.
        """
        self._shell = shell
        self._answer = answer
        self._ours, self._theirs = socket.socketpair()
        lock, self._lock = tempfile.mkstemp(prefix="chief-line-")
        os.close(lock)
        self._task: asyncio.Task[None] | None = None
        self._answering = False
        self._cut = False

    @property
    def fd(self) -> int:
        """The file number the shell must inherit."""
        return self._theirs.fileno()

    @property
    def env(self) -> dict[str, str]:
        """What tells a program in the shell where the line is."""
        return {LINE_ENV: str(self.fd), LOCK_ENV: self._lock}

    def serve(self) -> None:
        """Start answering; the shell has its own copy of its end by now."""
        self._theirs.close()
        self._task = asyncio.create_task(self._serve())

    def cut(self) -> None:
        """Give no more answers from now on; :meth:`close` does the rest."""
        self._cut = True

    async def close(self) -> None:
        """Hang up, letting an answer in progress end first; may be called again."""
        self._theirs.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._lock)
        if self._task is None:
            self._ours.close()
        else:
            # Cancelling inside a database call would strand its connection.
            if not self._answering:
                self._task.cancel()
            else:
                # macOS refuses this once the shell's end is gone, which ends it too.
                with contextlib.suppress(OSError):
                    self._ours.shutdown(socket.SHUT_RDWR)
            # Not a plain await: cancelling this wait must not reach the answer.
            await asyncio.wait({self._task})

    async def _serve(self) -> None:
        reader, writer = await asyncio.open_connection(sock=self._ours, limit=ASK_LIMIT)
        try:
            while question := await reader.readline():
                self._answering = True
                reply = await self._reply(question)
                self._answering = False
                if self._cut:
                    break
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
        except (ValueError, OSError) as error:
            # A question over the limit, or a shell that is gone.
            logger.warning("the line of shell %s closed: %s", self._shell, error)
        finally:
            writer.close()

    async def _reply(self, question: bytes) -> dict[str, Any]:
        try:
            asked = json.loads(question)
        except (ValueError, RecursionError):
            asked = None
        if not isinstance(asked, dict):
            return {"error": "a question is one JSON object"}
        try:
            reply = await self._answer(self._shell, asked)
        except Exception:
            logger.exception("no answer for shell %s", self._shell)
            reply = {"error": "chief could not answer; its log says why"}
        return {**reply, "id": asked.get("id")}
