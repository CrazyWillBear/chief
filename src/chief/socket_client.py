"""Thin unix-socket client for the daemon.

Shared wire encoding for the interactive ``chief-cli`` REPL and one-shot control
commands like ``chief compact``. The protocol is newline-delimited JSON:
outbound ``{"thread", "text"}``; inbound ``{"type": "delta"|"final", "text", ...}``.
"""

import asyncio
import json
from collections.abc import Sequence

#: The most one frame may hold, both ways: a long message, or a reply to it.
FRAME_LIMIT = 4 * 1024 * 1024

#: How a reply starts when the daemon refused the request, not answered it.
_REFUSALS = ("error: ", "usage: ", "unknown command ")


def encode(thread: str, text: str) -> bytes:
    """Frame one outbound message for the daemon socket.

    Args:
        thread: Conversation thread name.
        text: The message text.

    Returns:
        The newline-terminated JSON bytes to write.
    """
    return json.dumps({"thread": thread, "text": text}).encode() + b"\n"


def command_line(name: str, words: Sequence[str]) -> str:
    """Build the text that sends ``/name`` with its words exactly as given.

    Args:
        name: The command, without the slash.
        words: The words, as the terminal received them.

    Returns:
        The text to send, its words JSON-encoded after the name.
    """
    return f"/{name} {json.dumps(list(words))}"


def read_command_words(args: str) -> list[str] | None:
    """Read the words :func:`command_line` wrote, if ``args`` holds them.

    Args:
        args: The argument text of a command.

    Returns:
        The words, or None when ``args`` is not a JSON list of strings.
    """
    if not args.startswith("["):
        return None
    try:
        words = json.loads(args)
    except json.JSONDecodeError:
        return None
    if isinstance(words, list) and all(isinstance(word, str) for word in words):
        return words
    return None


def refused(reply: str) -> bool:
    """Tell whether a reply refuses the request rather than answering it.

    Args:
        reply: The daemon's reply text.

    Returns:
        True for an ``error:``, ``usage:`` or unknown-command reply.
    """
    return reply.startswith(_REFUSALS)


async def send_once(
    socket_path: str, thread: str, text: str, *, read_timeout: float = 300.0
) -> str:
    """Send one message, return the daemon's final reply text, and disconnect.

    Deltas (if any) are accumulated; the final frame's own text wins when set.

    Args:
        socket_path: The daemon's unix socket.
        thread: Conversation thread name.
        text: The message text.
        read_timeout: Seconds the daemon may stay silent, so a manual ``chief
            compact`` at a terminal can't hang forever.

    Returns:
        The reply text.

    Raises:
        ConnectionError: If the daemon is unreachable, sends a malformed frame,
            closes early, or stays silent past ``read_timeout``.
    """
    try:
        reader, writer = await asyncio.open_unix_connection(
            socket_path, limit=FRAME_LIMIT
        )
    except OSError as exc:
        raise ConnectionError(
            f"can't reach daemon at {socket_path} — is chief running? ({exc})"
        ) from exc
    try:
        writer.write(encode(thread, text))
        await writer.drain()
        streamed: list[str] = []
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=read_timeout)
            except TimeoutError as exc:
                raise ConnectionError(
                    f"daemon silent for {read_timeout:.0f}s — stopped waiting; "
                    "the turn may still be running"
                ) from exc
            if not line:
                raise ConnectionError("daemon closed the connection before replying")
            try:
                frame = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ConnectionError(f"daemon sent a malformed frame: {exc}") from exc
            if frame.get("type") == "delta":
                streamed.append(frame.get("text", ""))
            else:
                return frame.get("text") or "".join(streamed)
    finally:
        writer.close()
