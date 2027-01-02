"""Deterministic fake provider — the one scripted fake CI is allowed (PRD #183).

It implements the same seam as real providers, so integration tests drive the
real daemon round-trip with only the model call swapped out.
"""

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Adapter
from chief.agent.manager import SessionManager
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    ProviderEvent,
    Sampling,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from chief.tools import Tool, ToolRegistry
from chief.typesafe import TypeSafeClient

#: One scripted model call: the events it streams, or the error it raises.
Turn = list[ProviderEvent] | Exception


@dataclass
class _Route:
    marker: str
    script: list[Turn]
    hold: asyncio.Event | None


class FakeProvider:
    """Plays back scripted event streams, one script entry per model call.

    ``tool_specs`` holds the tool specs offered on each call, so a boot test
    can prove which tools actually reached the model; ``samplings`` the
    effort and temperature each call asked for.
    """

    def __init__(self, script: Sequence[Turn]) -> None:
        self._script = list(script)
        self.calls: list[list[dict[str, Any]]] = []
        self.models: list[str] = []
        self.tool_specs: list[list[ToolSpec]] = []
        self.samplings: list[Sampling] = []
        # Optional handshake for concurrency tests: when set, each call waits
        # here after recording itself, so tests control interleaving.
        self.gate: asyncio.Event | None = None
        # Set as each call records itself (before the gate), so a test can wait
        # until a turn is provably at the model instead of sleeping.
        self.entered = asyncio.Event()
        self._routes: list[_Route] = []

    def then(self, *turns: Turn) -> None:
        """Play these next on the shared script, before what is left of it."""
        self._script[:0] = turns

    def route(
        self,
        marker: str,
        script: Sequence[Turn],
        hold: asyncio.Event | None = None,
    ) -> None:
        """Play calls whose messages contain ``marker`` from ``script`` instead
        of the shared one (first matching route wins) — for multi-session tests
        whose turns interleave in an order the shared FIFO can't pin down.
        ``hold`` parks this route's *first* call (after recording it) until set,
        so a test can keep one session mid-turn."""
        self._routes.append(_Route(marker, list(script), hold))

    def _route_for(self, messages: list[dict[str, Any]]) -> "_Route | None":
        seen = json.dumps(messages, default=str)
        return next((r for r in self._routes if r.marker in seen), None)

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        self.models.append(model)
        self.calls.append([dict(m) for m in messages])
        self.tool_specs.append(list(tools))
        self.samplings.append(sampling)
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        route = self._route_for(messages)
        if route is not None and route.hold is not None:
            hold, route.hold = route.hold, None
            await hold.wait()
        script = route.script if route is not None else self._script
        turn = script.pop(0)
        if isinstance(turn, Exception):
            raise turn
        for event in turn:
            yield event


def calls_prompted(provider: FakeProvider, prompt: str) -> list[int]:
    """The index of each model call whose system prompt contains ``prompt``."""
    return [i for i, c in enumerate(provider.calls) if prompt in str(c[0]["content"])]


def disk_settings(thread_key: str) -> dict[str, object]:
    """A thread's ``Settings.yaml`` as written to disk; ``{}`` when absent or empty."""
    path = session_dir(thread_key) / SETTINGS_FILE
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_bytes()) or {}


def write_settings(thread_key: str, text: str) -> None:
    """Hand-write a thread's ``Settings.yaml``, as the owner would."""
    path = session_dir(thread_key)
    path.mkdir(parents=True, exist_ok=True)
    (path / SETTINGS_FILE).write_text(text)


#: Stored stream policies no code can read: a wrong value, a wrong shape, not JSON.
bad_stream_policies = pytest.mark.parametrize(
    "stored", ['{"results": "nonsense"}', "[1]", "{not json"]
)


async def store_stream_policy(engine: AsyncEngine, thread_key: str, raw: str) -> None:
    """Write a thread's stream policy as raw text, past every check."""
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE sessions SET stream_policy = :raw WHERE thread_key = :key"),
            {"raw": raw, "key": thread_key},
        )


def text_turn(text: str) -> list[ProviderEvent]:
    """Script entry for a plain streamed text reply."""
    deltas: list[ProviderEvent] = [TextDelta(c) for c in _split(text)]
    return [*deltas, Completion(text=text)]


def tool_turn(
    name: str, arguments: dict[str, Any], call_id: str = "call-1"
) -> list[ProviderEvent]:
    """Script entry: the model requests one tool call and no text."""
    return [
        Completion(
            text="", tool_calls=(ToolCall(id=call_id, name=name, arguments=arguments),)
        )
    ]


def step_turns(count: int, cost: float = 0.0) -> list[list[ProviderEvent]]:
    """Script ``count`` calls of the ``step`` tool, no two alike, at ``cost`` each."""
    return [
        [
            Completion(
                text="",
                tool_calls=(ToolCall(id=f"c{n}", name="step", arguments={"n": n}),),
                usage=Usage(cost=cost),
            )
        ]
        for n in range(1, count + 1)
    ]


def step_tools(on_step: Callable[[int], Awaitable[None]] | None = None) -> ToolRegistry:
    """The ``step`` tool of :func:`step_turns`; ``on_step`` sees each call's ``n``."""

    async def step(n: int) -> str:
        if on_step is not None:
            await on_step(n)
        return f"step {n} done"

    registry = ToolRegistry()
    registry.register(Tool(ToolSpec("step", "", {"type": "object"}), step))
    return registry


def _split(text: str) -> list[str]:
    mid = max(1, len(text) // 2)
    return [text[:mid], text[mid:]] if len(text) > 1 else [text]


class CapturingAdapter(Adapter):
    """A registered origin adapter that captures its outbound sends and
    deltas — the fake device transport at the edge (#277). Everything upstream
    of ``send`` (web route, dispatcher, session turn) is the real wiring."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[tuple[str, str]] = []
        self.deltas: list[tuple[str, str]] = []

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def send(self, thread_key: str, text: str) -> None:
        self.sent.append((thread_key, text))

    async def send_delta(self, thread_key: str, text: str) -> None:
        self.deltas.append((thread_key, text))


TypeSafeReply = Callable[
    [dict[str, Any], dict[str, Any]],
    dict[str, Any] | int | Awaitable[dict[str, Any] | int],
]


def typesafe_stub(
    reply: TypeSafeReply,
    delay_s: float = 0.0,
) -> tuple[TypeSafeClient, list[dict[str, Any]]]:
    """A real :class:`TypeSafeClient` over ``httpx.MockTransport`` — not a
    second fake. ``reply(state, questions)`` returns the raw ``answers`` JSON,
    or an int HTTP status to fail with. Returns the client and the request
    bodies it sent. Each request waits ``delay_s``; ``reply`` may be async."""
    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        await asyncio.sleep(delay_s)
        answers = reply(body["state"], body["questions"])
        if inspect.isawaitable(answers):
            answers = await answers
        if isinstance(answers, int):
            return httpx.Response(answers, text="stub failure")
        return httpx.Response(
            200,
            json={
                "answers": answers,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TypeSafeClient("ts-test", client=client), bodies


def set_default_autocompact(manager: SessionManager, limit: int) -> None:
    """Give the default profile a compaction limit, live."""
    defaults = manager.defaults
    spec = replace(defaults.spec, autocompact=limit)
    profiles = {**defaults.profiles, defaults.default: spec}
    manager.set_profiles(profiles, defaults.default)
