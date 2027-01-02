"""chief-cli: a terminal client for the daemon's unix socket.

A thin client only — quitting it leaves the daemon running.
"""

import argparse
import asyncio
import contextlib
import json
import sys
import threading
from collections import deque
from typing import NoReturn

from chief.home import chief_home
from chief.socket_client import FRAME_LIMIT, encode

DAEMON_GONE = "connection closed by daemon"
# How long a ``/stop`` that came too late may take to say so.
STOP_ANSWER_SECONDS = 0.5


def _daemon_gone() -> NoReturn:
    print(f"\n{DAEMON_GONE}")
    sys.exit(1)


def main() -> None:
    """Entry point for the ``chief-cli`` script."""
    parser = argparse.ArgumentParser(description="Chat with the chief daemon.")
    parser.add_argument(
        "--socket",
        default=str(chief_home() / "data" / "chief.sock"),
        help="daemon socket path",
    )
    parser.add_argument("--thread", default="main", help="conversation thread name")
    args = parser.parse_args()
    try:
        asyncio.run(_repl(args.socket, args.thread))
    except (KeyboardInterrupt, EOFError):
        print()


async def _repl(socket_path: str, thread: str) -> None:
    try:
        reader, writer = await asyncio.open_unix_connection(
            socket_path, limit=FRAME_LIMIT
        )
    except (ConnectionRefusedError, FileNotFoundError):
        print(f"cannot reach daemon at {socket_path} — is chief running?")
        sys.exit(1)
    held: deque[str] = deque()  # typed during a reply, sent after it
    typing: asyncio.Future[str] | None = None  # a line being read
    while True:
        if held:
            text = held.popleft()
        elif typing is None:
            text = await _read_line("> ")
        else:
            print("> ", end="", flush=True)
            text, typing = await typing, None
        if not text.strip():
            continue
        try:
            writer.write(encode(thread, text))
            await writer.drain()
            typing = await _await_reply(reader, writer, thread, held, typing)
        except ConnectionError:  # the daemon went away before or during the reply
            _daemon_gone()


async def _await_reply(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    thread: str,
    held: deque[str],
    typing: asyncio.Future[str] | None,
) -> asyncio.Future[str] | None:
    """Print the reply, sending a ``/stop`` typed meanwhile at once.

    Returns:
        The line still being read, if any.
    """
    reply: asyncio.Future[bool] = asyncio.create_task(_print_reply(reader))
    stopped = False
    while not reply.done():
        typing = typing or _read_line("")
        if typing.done() and typing.exception():
            break  # no more input: only the reply is left to wait for
        waiting: list[asyncio.Future[bool] | asyncio.Future[str]] = [reply, typing]
        await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if typing.done() and not typing.exception():
            line, typing = typing.result(), None
            if line.strip() == "/stop":
                writer.write(encode(thread, line))
                await writer.drain()
                stopped = True
            else:
                held.append(line)
    if not await reply:
        _daemon_gone()
    if stopped:
        # A turn that ended first leaves the stop an answer of its own.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_print_reply(reader), STOP_ANSWER_SECONDS)
    return typing


def _read_line(prompt: str) -> asyncio.Future[str]:
    """Read one typed line on a thread of its own, which never holds up an exit."""
    loop = asyncio.get_running_loop()
    line: asyncio.Future[str] = loop.create_future()

    def settle(text: str, error: BaseException | None) -> None:
        if line.done():
            return
        if error is None:
            line.set_result(text)
        else:
            line.set_exception(error)

    def read() -> None:
        try:
            text, error = input(prompt), None
        except (EOFError, OSError) as failed:
            text, error = "", failed
        with contextlib.suppress(RuntimeError):  # the client has quit meanwhile
            loop.call_soon_threadsafe(settle, text, error)

    threading.Thread(target=read, daemon=True).start()
    return line


async def _print_reply(reader: asyncio.StreamReader) -> bool:
    """Print streamed deltas until the final frame; False if the daemon went away."""
    streamed = ""
    while line := await reader.readline():
        frame = json.loads(line)
        if frame["type"] == "delta":
            print(frame["text"], end="", flush=True)
            streamed += frame["text"]
        else:
            # Printed unless the deltas rendered it: a stop or a card comes after
            # text that already streamed.
            if frame["text"].strip() not in streamed:
                print(("\n" if streamed else "") + frame["text"], end="")
            print()
            return True
    return False


if __name__ == "__main__":
    main()
