"""``text_owner``: texts the owner from their own iMessage thread, nowhere else."""

import time

import pytest

from chief.agent.text_owner import (
    TEXT_OWNER,
    TEXTED,
    Unconfirmed,
    register_text_owner_tool,
)
from chief.provider.base import ToolCall
from chief.tools import SentText, ToolContext, ToolRegistry

OWNER = "+1555"


def _registry(
    sent: list[tuple[str, str]], error: Exception | None = None
) -> ToolRegistry:
    async def send(thread: str, text: str) -> None:
        if error is not None:
            raise error
        sent.append((thread, text))

    registry = ToolRegistry()
    register_text_owner_tool(
        registry, lambda channel, thread: channel == "web" or thread == OWNER, send
    )
    return registry


def _call(text: str) -> ToolCall:
    return ToolCall(id="c1", name=TEXT_OWNER, arguments={"text": text})


async def test_it_texts_the_owner_on_their_own_thread() -> None:
    sent: list[tuple[str, str]] = []
    result = await _registry(sent).dispatch(_call("hi"), ToolContext(OWNER, "imessage"))
    assert result == TEXTED
    assert sent == [(OWNER, "hi")]


async def test_a_text_that_went_out_says_when_its_send_began() -> None:
    sending: list[float] = []

    async def send(thread: str, text: str) -> None:
        sending.append(time.time())

    registry = ToolRegistry()
    register_text_owner_tool(registry, lambda channel, thread: True, send)
    before = time.time()
    result = await registry.dispatch(_call("hi"), ToolContext(OWNER, "imessage"))
    assert isinstance(result, SentText)
    assert before <= result.at <= sending[0]


@pytest.mark.parametrize(
    "context",
    [
        ToolContext("web:main", "web"),
        ToolContext("cli:t", "cli"),
        ToolContext("+1999", "imessage"),
        ToolContext(OWNER, "imessage", subagent="sub:1"),
        None,
    ],
    ids=["web", "cli", "non-owner", "subagent", "no-context"],
)
async def test_it_refuses_everywhere_else(context: ToolContext | None) -> None:
    sent: list[tuple[str, str]] = []
    result = await _registry(sent).dispatch(_call("hi"), context)
    assert result.startswith("error:")
    assert sent == []


async def test_a_blank_text_is_refused() -> None:
    sent: list[tuple[str, str]] = []
    context = ToolContext(OWNER, "imessage")
    assert (await _registry(sent).dispatch(_call(" \n"), context)).startswith("error:")
    assert sent == []


async def test_a_failed_send_is_an_error() -> None:
    registry = _registry([], RuntimeError("osascript failed"))
    result = await registry.dispatch(_call("hi"), ToolContext(OWNER, "imessage"))
    assert result.startswith("error:") and "osascript failed" in result


async def test_an_unconfirmed_text_counts_but_chief_hears_of_the_doubt() -> None:
    """Told that no text went out, the model would send it again."""
    result = await _registry([], Unconfirmed()).dispatch(
        _call("hi"), ToolContext(OWNER, "imessage")
    )
    assert result.startswith(TEXTED) and "Do not send it again" in result
    assert not isinstance(result, SentText)


def test_it_is_not_read_only() -> None:
    # A readonly subagent profile must not be offered a tool that sends.
    (spec,) = _registry([]).specs()
    assert not spec.read_only
