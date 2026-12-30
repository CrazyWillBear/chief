"""``reply``: answers in the chat it is called from, for chats with other people."""

import pytest

from chief.agent.chat_reply import REPLIED, register_reply_tool
from chief.provider.base import ToolCall
from chief.recipients import REPLY
from chief.tools import ToolContext, ToolRegistry

OWNER = "+1555"
THREAD = "+1999"
GROUP = "0123456789abcdef0123456789abcdef"
OTHER_GROUP = "fedcba9876543210fedcba9876543210"


class FakeImsg:
    """Records each imsg call and answers ``chats --json`` with ``chats``."""

    def __init__(self, chats: str = "[]", error: Exception | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.chats = chats
        self.error = error

    async def __call__(self, *argv: str) -> str:
        self.calls.append(argv)
        if self.error is not None:
            raise self.error
        return self.chats if argv == ("chats", "--json") else ""


def _registry(sent: list[tuple[str, str]], imsg: FakeImsg) -> ToolRegistry:
    async def send(thread: str, text: str) -> None:
        sent.append((thread, text))

    registry = ToolRegistry()
    register_reply_tool(
        registry,
        lambda channel, thread: channel == "web" or thread == OWNER,
        send,
        imsg,
    )
    return registry


def _call(text: str) -> ToolCall:
    return ToolCall(id="c1", name=REPLY, arguments={"text": text})


async def test_a_one_to_one_chat_is_answered_through_the_core_adapter() -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg()
    result = await _registry(sent, imsg).dispatch(
        _call("hi"), ToolContext(THREAD, "imessage")
    )
    assert result == REPLIED
    assert sent == [(THREAD, "hi")]
    assert imsg.calls == []


async def test_a_group_is_answered_through_imsg_by_its_one_chat_id() -> None:
    sent: list[tuple[str, str]] = []
    chats = (
        f'[{{"id": 7, "chat_identifier": "{GROUP}"}},'
        f' {{"id": 9, "chat_identifier": "{OTHER_GROUP}"}}]'
    )
    imsg = FakeImsg(chats)
    result = await _registry(sent, imsg).dispatch(
        _call("hi all"), ToolContext(GROUP, "imessage")
    )
    assert result == REPLIED
    assert sent == []
    assert imsg.calls == [
        ("chats", "--json"),
        ("send", "--chat-id", "7", "--text", "hi all"),
    ]


@pytest.mark.parametrize(
    "chats",
    [
        "[]",
        f'[{{"id": 7, "chat_identifier": "{GROUP}"}},'
        f' {{"id": 8, "chat_identifier": "{GROUP}"}}]',
    ],
    ids=["no-match", "two-matches"],
)
async def test_a_group_matching_no_single_chat_is_refused(chats: str) -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg(chats)
    result = await _registry(sent, imsg).dispatch(
        _call("hi"), ToolContext(GROUP, "imessage")
    )
    assert result.startswith("error:")
    assert imsg.calls == [("chats", "--json")]


async def test_the_owners_own_handle_is_refused() -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg()
    result = await _registry(sent, imsg).dispatch(
        _call("hi"), ToolContext(OWNER, "imessage")
    )
    assert result.startswith("error:")
    assert sent == [] and imsg.calls == []


@pytest.mark.parametrize(
    "context",
    [
        ToolContext("web:main", "web"),
        ToolContext("cli:t", "cli"),
        ToolContext(THREAD, "imessage", subagent="sub:1"),
        None,
    ],
    ids=["web", "cli", "subagent", "no-context"],
)
async def test_it_refuses_outside_a_chat_with_others(
    context: ToolContext | None,
) -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg()
    result = await _registry(sent, imsg).dispatch(_call("hi"), context)
    assert result.startswith("error:")
    assert sent == [] and imsg.calls == []


async def test_a_blank_text_is_refused() -> None:
    sent: list[tuple[str, str]] = []
    result = await _registry(sent, FakeImsg()).dispatch(
        _call(" \n"), ToolContext(THREAD, "imessage")
    )
    assert result.startswith("error:")
    assert sent == []


async def test_a_failed_send_is_reported_to_the_model() -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg(error=RuntimeError("imsg failed: no chat"))
    result = await _registry(sent, imsg).dispatch(
        _call("hi"), ToolContext(GROUP, "imessage")
    )
    assert result == "error: reply did not send: imsg failed: no chat"


async def test_reply_takes_no_recipient() -> None:
    registry = _registry([], FakeImsg())
    spec = next(s for s in registry.specs() if s.name == REPLY)
    assert set(spec.parameters["properties"]) == {"text"}
