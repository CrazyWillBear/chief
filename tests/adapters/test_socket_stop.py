"""Stopping the socket adapter waits for its handlers to end.

A handler cancelled inside a database call must finish its clean-up before the
stop returns: a second cancel during that call hangs the exit.
"""

import asyncio
from pathlib import Path

from chief.adapters.base import Message
from chief.adapters.socket import SocketAdapter

BOUND = 10  # seconds; a stop still running after this is a failure


async def test_stop_returns_only_once_a_cancelled_handler_has_ended(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    ended = asyncio.Event()

    async def handle(message: Message) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()  # held in its clean-up after the cancel
            ended.set()
            raise

    adapter = SocketAdapter(tmp_path / "chief.sock", handle)
    await adapter.start()
    _, writer = await asyncio.open_unix_connection(str(tmp_path / "chief.sock"))
    writer.write(b'{"text": "hi"}\n')
    await writer.drain()
    try:
        await asyncio.wait_for(started.wait(), BOUND)

        writer.close()  # the owner's client leaves, as it does before a stop
        stopping = asyncio.create_task(adapter.stop())
        await asyncio.wait_for(cleaning.wait(), BOUND)
        await asyncio.sleep(0)
        assert not stopping.done()  # still waiting on the held handler

        release.set()
        await asyncio.wait_for(stopping, BOUND)
        assert ended.is_set()
    finally:
        release.set()
