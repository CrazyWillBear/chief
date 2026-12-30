"""``reply``: answers in the chat it is called from, for chats with other people."""

import pytest

from chief.agent.chat_reply import REPLIED, register_reply_tool
from chief.agent.text_owner import Unconfirmed
from chief.handover import BOOT, DESKTOP_CLOSED, JOB_ENV
from chief.provider.base import ToolCall
from chief.recipients import REPLY
from chief.tools import ToolContext, ToolRegistry

OWNER = "+1555"
THREAD = "+1999"
GROUP = "0123456789abcdef0123456789abcdef"


class FakeImsg:
    """Takes only the group send the imsg skill documents, and records each call."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.error = error

    async def __call__(self, *argv: str) -> str:
        self.calls.append(argv)
        match argv:
            case ("send", "--chat-identifier", _, "--text", _):
                if self.error is not None:
                    raise self.error
                return ""
        raise RuntimeError(f"imsg failed: unexpected arguments {argv}")


def _registry(
    sent: list[tuple[str, str]], imsg: FakeImsg, error: Exception | None = None
) -> ToolRegistry:
    async def send(thread: str, text: str) -> None:
        if error is not None:
            raise error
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


async def test_a_group_is_answered_through_imsg_by_its_own_identifier() -> None:
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg()
    result = await _registry(sent, imsg).dispatch(
        _call("hi all"), ToolContext(GROUP, "imessage")
    )
    assert result == REPLIED
    assert sent == []
    assert imsg.calls == [("send", "--chat-identifier", GROUP, "--text", "hi all")]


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


async def test_an_unconfirmed_reply_counts_but_chief_hears_of_the_doubt() -> None:
    """Told that nothing was sent, the model would send it again."""
    result = await _registry([], FakeImsg(), Unconfirmed()).dispatch(
        _call("hi"), ToolContext(THREAD, "imessage")
    )
    assert result.startswith("ok: sent to this chat")
    assert "not confirmed" in result and "Do not send it again" in result


@pytest.mark.parametrize("thread", [THREAD, GROUP], ids=["one-to-one", "group"])
async def test_with_the_desktop_closed_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, thread: str
) -> None:
    monkeypatch.setenv(JOB_ENV, BOOT)
    sent: list[tuple[str, str]] = []
    imsg = FakeImsg()
    result = await _registry(sent, imsg).dispatch(
        _call("hi"), ToolContext(thread, "imessage")
    )
    assert result == f"error: reply did not send: {DESKTOP_CLOSED}"
    assert sent == [] and imsg.calls == []


async def test_reply_takes_no_recipient() -> None:
    registry = _registry([], FakeImsg())
    spec = next(s for s in registry.specs() if s.name == REPLY)
    assert set(spec.parameters["properties"]) == {"text"}
