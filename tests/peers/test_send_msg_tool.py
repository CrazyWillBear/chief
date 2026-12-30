"""The ``send_msg`` tool's own refusals, before the router sees a call."""

from typing import Any, cast

from chief.peers.router import PeerRouter
from chief.peers.tools import register_send_msg_tool
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry


class _Router:
    """Records what the tool hands the router; refuses nothing itself."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def send(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("send")
        return "sent"

    async def send_from_subagent(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("send_from_subagent")
        return "sent"


async def _call(context: ToolContext, arguments: dict[str, Any]) -> tuple[str, _Router]:
    router = _Router()
    registry = ToolRegistry()
    register_send_msg_tool(registry, cast(PeerRouter, router))
    call = ToolCall(id="c", name="send_msg", arguments=arguments)
    return await registry.dispatch(call, context), router


async def test_a_subagent_cannot_ask_to_be_told_when_a_session_stops() -> None:
    context = ToolContext("web:a", "web", subagent="sub:web:a:1")
    result, router = await _call(
        context, {"to": "web:a", "text": "x", "tell_on_stop": True}
    )
    assert result.startswith("error: a subagent")
    assert router.calls == []
