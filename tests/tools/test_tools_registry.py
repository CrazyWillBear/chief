"""Tool registry: registration and dispatch, including every failure path."""

import pytest

from chief.provider.base import ToolCall, ToolSpec
from chief.tools import NeedsNetwork, OfferScope, Tool, ToolRegistry

ECHO_SPEC = ToolSpec(
    name="echo",
    description="Echo the input back.",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
)


async def _echo(text: str) -> str:
    return f"echo: {text}"


def make_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=_echo))
    return registry


async def test_dispatch_runs_the_handler() -> None:
    registry = make_registry()
    result = await registry.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "hi"})
    )
    assert result == "echo: hi"


async def test_dispatch_unknown_tool_returns_error_string() -> None:
    registry = make_registry()
    result = await registry.dispatch(ToolCall(id="1", name="nope", arguments={}))
    assert result.startswith("error: unknown tool 'nope'")


async def test_dispatch_bad_arguments_returns_error_string() -> None:
    registry = make_registry()
    result = await registry.dispatch(
        ToolCall(id="1", name="echo", arguments={"wrong": "kwarg"})
    )
    assert result.startswith("error: bad arguments for 'echo'")


async def test_dispatch_handler_crash_returns_error_string() -> None:
    async def boom(text: str) -> str:
        raise ValueError("kaboom")

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=boom))
    result = await registry.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "x"})
    )
    assert result == "error: tool 'echo' failed: kaboom"


def test_duplicate_registration_raises() -> None:
    registry = make_registry()
    with pytest.raises(ValueError, match="duplicate tool name: echo"):
        registry.register(Tool(spec=ECHO_SPEC, handler=_echo))


def test_specs_lists_registered_tools() -> None:
    registry = make_registry()
    assert registry.specs() == [ECHO_SPEC]


async def test_dispatch_keeps_a_needs_network_result() -> None:
    async def held(text: str) -> str:
        return NeedsNetwork(text, cwd="/w")

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=held))
    result = await registry.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "t"})
    )
    assert isinstance(result, NeedsNetwork)
    assert result == "t" and result.cwd == "/w"


async def test_offer_scope_hides_a_tool_outside_the_session_set() -> None:
    ran: list[str] = []

    async def shell(command: str) -> str:
        ran.append(command)
        return "ran"

    registry = make_registry()
    registry.register(
        Tool(
            spec=ToolSpec(name="shell", description=".", parameters={}),
            handler=shell,
        )
    )
    scoped = OfferScope(registry, {}, lambda name: name == "echo")
    assert [s.name for s in scoped.specs()] == ["echo"]
    refused = await scoped.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": "ls"})
    )
    assert refused == "error: tool 'shell' is not available here"
    assert ran == []


async def test_offer_scope_needs_the_set_and_the_offer() -> None:
    registry = make_registry()
    scoped = OfferScope(registry, {"echo": lambda: False}, lambda name: name == "echo")
    assert scoped.specs() == []


async def test_offer_scope_asks_its_set_at_each_call() -> None:
    registry = make_registry()
    admitted = {"echo": True}
    scoped = OfferScope(registry, {}, lambda name: admitted[name])
    assert [s.name for s in scoped.specs()] == ["echo"]
    admitted["echo"] = False
    assert scoped.specs() == []
    refused = await scoped.dispatch(ToolCall(id="1", name="echo", arguments={}))
    assert refused == "error: tool 'echo' is not available here"
