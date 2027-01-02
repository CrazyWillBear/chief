"""Daemon-level integration: inbound socket frame → session → tool loop →
outbound frames, with committed DB state. Only the LLM provider is faked
(PRD #183 testing seam)."""

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import Message
from chief.adapters.socket import SocketAdapter
from chief.agent.manager import SessionManager
from chief.cli import _repl
from chief.dispatch import Dispatcher
from chief.home import code_dir
from chief.persistence.store import MessageStore
from chief.provider.base import Completion, ToolCall, ToolSpec
from chief.tools import Tool, ToolRegistry
from tests.fakes import FakeProvider, text_turn

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]

ConnHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def unix_server(handler: ConnHandler, path: Path) -> AsyncIterator[None]:
    """Run a throwaway unix server for the length of a `with` block.

    Teardown is bounded: on CPython 3.12 ``Server.wait_closed()`` blocks forever
    when a client closed the connection mid-exchange (as these send_once tests
    do on purpose), so cap the wait instead of hanging the whole suite.
    """
    server = await asyncio.start_unix_server(handler, str(path))
    try:
        yield
    finally:
        server.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.wait_closed(), timeout=1.0)


def clock_registry() -> ToolRegistry:
    async def clock() -> str:
        return "12:00"

    registry = ToolRegistry()
    registry.register(
        Tool(
            spec=ToolSpec(
                name="clock",
                description="Read the clock.",
                parameters={"type": "object"},
            ),
            handler=clock,
        )
    )
    return registry


async def start_daemon(
    provider: FakeProvider, store: MessageStore, socket_path: Path
) -> SocketAdapter:
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: clock_registry(),
        store=store,
        default_model="test-model",
        system_prompt="test system prompt",
        max_concurrent=4,
    )
    dispatcher = Dispatcher(manager)
    adapter = SocketAdapter(socket_path, dispatcher.handle)
    dispatcher.register(adapter)
    await adapter.start()
    return adapter


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider([text_turn("hello owner")])


@pytest.fixture
async def connection(
    provider: FakeProvider,
    store: MessageStore,
    sock_path: Path,
) -> AsyncIterator[Streams]:
    adapter = await start_daemon(provider, store, sock_path)
    reader, writer = await asyncio.open_unix_connection(str(sock_path))
    yield reader, writer
    writer.close()
    await adapter.stop()


async def ask(streams: Streams, text: str, thread: str = "t1") -> list[dict[str, Any]]:
    reader, writer = streams
    writer.write(json.dumps({"thread": thread, "text": text}).encode() + b"\n")
    await writer.drain()
    frames = []
    while line := await reader.readline():
        frame = json.loads(line)
        frames.append(frame)
        if frame["type"] == "final":
            return frames
    raise AssertionError("connection closed before a final frame")


async def test_round_trip_streams_then_finalizes(
    connection: Streams, store: MessageStore
) -> None:
    frames = await ask(connection, "hi")
    assert [f["type"] for f in frames] == ["delta", "delta", "final"]
    assert frames[-1] == {"type": "final", "thread": "cli:t1", "text": "hello owner"}
    saved = await store.load("cli:t1")
    assert saved == [
        {"role": "user", "content": "hi", "sender": "owner"},
        {"role": "assistant", "content": "hello owner"},
    ]


async def test_round_trip_through_a_tool_call(
    store: MessageStore, sock_path: Path
) -> None:
    call = ToolCall(id="c1", name="clock", arguments={})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("it is 12:00")]
    )
    adapter = await start_daemon(provider, store, sock_path)
    streams = await asyncio.open_unix_connection(str(sock_path))
    try:
        frames = await ask(streams, "what time is it?")
        assert frames[-1]["text"] == "it is 12:00"
        saved = await store.load("cli:t1")
        roles = [m["role"] for m in saved]
        assert roles == ["user", "assistant", "tool", "assistant"]
        assert saved[2]["content"] == "12:00"
    finally:
        streams[1].close()
        await adapter.stop()


async def test_malformed_frame_is_dropped_and_connection_survives(
    connection: Streams,
) -> None:
    reader, writer = connection
    writer.write(b"this is not json\n")
    await writer.drain()
    frames = await ask(connection, "hi")
    assert frames[-1]["text"] == "hello owner"


@pytest.mark.parametrize(
    "frame",
    [b"5\n", b"[]\n", b'"x"\n', b"null\n", b"\xff\xfe\n", b"[" * 100_000 + b"\n"],
    ids=["number", "list", "string", "null", "bad-bytes", "too-deep"],
)
async def test_a_frame_that_is_not_a_json_object_is_dropped_and_connection_survives(
    connection: Streams, frame: bytes
) -> None:
    _, writer = connection
    writer.write(frame)
    await writer.drain()
    frames = await ask(connection, "hi")
    assert frames[-1]["text"] == "hello owner"


async def test_send_once_read_timeout_raises_connection_error(
    sock_path: Path,
) -> None:
    """A daemon that accepts but never replies must not hang the client."""
    from chief.socket_client import send_once

    async def silent(_r: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        await asyncio.sleep(5)

    async with unix_server(silent, sock_path):
        with pytest.raises(
            ConnectionError, match="stopped waiting; the turn may still be running"
        ):
            await send_once(str(sock_path), "t", "hi", read_timeout=0.05)


async def test_send_once_malformed_frame_raises_connection_error(
    sock_path: Path,
) -> None:
    """A malformed reply surfaces as ConnectionError, not a raw JSONDecodeError."""
    from chief.socket_client import send_once

    async def garbage(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.write(b"not json\n")
        await writer.drain()

    async with unix_server(garbage, sock_path):
        with pytest.raises(ConnectionError, match="malformed"):
            await send_once(str(sock_path), "t", "hi")


async def test_send_once_compacts_a_named_thread(
    store: MessageStore, sock_path: Path
) -> None:
    """`chief compact <thread>` path: a one-shot socket client sends /compact
    aimed at another thread, and the daemon force-compacts it in-process."""
    from chief.agent.compaction import Compactor
    from chief.bus import EventBus
    from chief.classifiers import Classifier, ClassifierRegistry
    from chief.commands import CommandSet
    from chief.cron.service import CronService
    from chief.monitors.service import MonitorService
    from chief.provider.base import NOTE_PREFIX
    from chief.socket_client import send_once
    from tests.agent.test_compaction import FixedWindow, chat

    await store.ensure_session("+15551234567", "imessage")
    await store.append("+15551234567", chat(20))

    provider = FakeProvider([text_turn("nightly note")])
    manager = SessionManager(
        provider=provider,
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="test-model",
        system_prompt="s",
        max_concurrent=4,
        compactor=Compactor(provider, "m", FixedWindow(10_000_000), keep_recent=4),
    )
    dispatcher = Dispatcher(manager)
    monitors = MonitorService(
        store._factory,
        EventBus(),
        dispatcher.handle,
        Classifier(
            FakeProvider([]), ClassifierRegistry(code_dir() / "core-classifiers"), "m"
        ),
    )
    commands = CommandSet(
        manager, monitors, CronService(store._factory, dispatcher.handle), store=store
    )
    dispatcher.set_commands(commands)
    adapter = SocketAdapter(sock_path, dispatcher.handle)
    dispatcher.register(adapter)
    await adapter.start()
    try:
        reply = await send_once(
            str(sock_path), "compact-job", "/compact thread=+15551234567"
        )
    finally:
        await adapter.stop()

    assert reply.startswith("compacted")
    persisted = await store.load("+15551234567")
    assert persisted[0]["content"].startswith(NOTE_PREFIX + "nightly note")


async def test_a_frame_over_64_kib_round_trips_both_ways(
    store: MessageStore, sock_path: Path
) -> None:
    """A long ``chief squad``/``chief session`` message and its reply both fit."""
    from chief.socket_client import send_once

    big = "x" * (100 * 1024)
    adapter = await start_daemon(FakeProvider([text_turn(big)]), store, sock_path)
    try:
        reply = await send_once(str(sock_path), "big", big)
    finally:
        await adapter.stop()
    assert reply == big
    assert (await store.load("cli:big"))[0]["content"] == big


async def test_an_os_error_on_connect_is_a_connection_error(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chief.socket_client import send_once

    async def denied(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(asyncio, "open_unix_connection", denied)
    with pytest.raises(ConnectionError, match="is chief running") as caught:
        await send_once(str(sock_path), "t", "hi")
    assert "Permission denied" in str(caught.value)


async def test_the_terminal_client_prints_a_reply_over_64_kb(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """asyncio's own limit for one line is 64 KB, and a whole reply is one line."""
    long = "x" * 100_000

    async def reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(json.dumps({"type": "final", "text": long}).encode() + b"\n")
        await writer.drain()

    typed = iter(["hi"])

    def type_once(prompt: str) -> str:
        try:
            return next(typed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", type_once)
    async with unix_server(reply, sock_path):
        with pytest.raises(EOFError):
            await _repl(str(sock_path), "main")

    assert long in capsys.readouterr().out


async def test_a_line_typed_after_the_daemon_went_away_says_so(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The client sat at the prompt while the daemon stopped; the next line typed
    ends with the same message as a reply cut off, not a traceback."""
    gone = threading.Event()

    def type_once_the_daemon_is_gone(prompt: str) -> str:
        gone.wait(10)
        return "hi"

    async def handle(message: Message) -> None:
        raise AssertionError("no line reaches a stopped daemon")

    adapter = SocketAdapter(sock_path, handle)
    await adapter.start()
    monkeypatch.setattr("builtins.input", type_once_the_daemon_is_gone)

    async def stop_once_the_client_is_at_the_prompt() -> None:
        async with asyncio.timeout(10):
            while not adapter._connections:
                await asyncio.sleep(0.01)
        await adapter.stop()
        gone.set()

    stopping = asyncio.create_task(stop_once_the_client_is_at_the_prompt())
    # Awaited directly: a SystemExit raised in a task would escape the loop.
    with pytest.raises(SystemExit) as exit_info:
        await _repl(str(sock_path), "main")
    await asyncio.wait_for(stopping, 10)
    assert exit_info.value.code == 1
    assert "connection closed by daemon" in capsys.readouterr().out


async def test_a_daemon_that_drops_the_connection_mid_reply_says_the_same(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def drop(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.close()  # no reply: the client reads the end of the connection

    monkeypatch.setattr("builtins.input", lambda prompt: "hi")
    async with unix_server(drop, sock_path):
        with pytest.raises(SystemExit) as exit_info:
            await _repl(str(sock_path), "main")
    assert exit_info.value.code == 1
    assert "connection closed by daemon" in capsys.readouterr().out


async def test_stop_typed_during_a_reply_is_sent_at_once(
    sock_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any other line typed meanwhile waits for the reply, as before."""
    got: list[str] = []

    async def daemon(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        async def read() -> None:
            got.append(json.loads(await reader.readline())["text"])

        def say(kind: str, text: str) -> None:
            writer.write(json.dumps({"type": kind, "text": text}).encode() + b"\n")

        await read()
        say("delta", "half an ans")
        await read()  # comes while the reply is still open
        say("final", "Stopped by the owner.")
        await read()
        say("final", "next answered")

    typed = iter(["go", "later", "/stop"])

    def type_lines(prompt: str) -> str:
        try:
            return next(typed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", type_lines)
    async with unix_server(daemon, sock_path):
        with pytest.raises(EOFError):
            await asyncio.wait_for(_repl(str(sock_path), "main"), 10)

    assert got == ["go", "/stop", "later"]
    out = capsys.readouterr().out
    assert "half an ans\nStopped by the owner." in out and "next answered" in out
