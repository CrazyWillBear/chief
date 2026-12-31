"""Pure view helpers: transcript rows and lazy tool-call lookup."""

import json
from typing import Any

from chief.agent.text_owner import TEXT_OWNER, TEXTED
from chief.provider.base import EMPTY_TURN
from chief.provider.images import GROUP_EARLIER, GROUP_KEY, MAIL_ID_KEY, UNSENT_KEY
from chief.web.view import find_tool_call, has_news, render_transcript


def _assistant_call(call_id: str, name: str, args: dict[str, object]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def test_a_synthetic_call_shows_its_cockpit_label_not_the_tool_name() -> None:
    message = _assistant_call("a1", "approval_result", {"card": 3})
    message["synthetic"] = "approval #3 → approved"

    assert render_transcript([message]) == [
        {"role": "tool", "call_id": "a1", "name": "approval #3 → approved"}
    ]


def test_render_transcript_interleaves_text_and_tool_rows() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "prompt"},
        {"role": "user", "content": "read that file"},
        _assistant_call("c1", "read_file", {"path": "/tmp/x"}),
        {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        {"role": "assistant", "content": "done reading"},
    ]
    assert render_transcript(messages) == [
        {"role": "owner", "text": "read that file"},
        {"role": "tool", "call_id": "c1", "name": "read_file"},
        {"role": "chief", "text": "done reading"},
    ]


def test_render_transcript_omits_args_and_results() -> None:
    """The row list carries no args/result bodies, however large — that's the
    lazy-load contract (#261): payload size tracks message count, not
    tool-output size."""
    huge_result = "x" * 5_000_000
    messages: list[dict[str, Any]] = [
        _assistant_call("c1", "shell", {"cmd": "cat big"}),
        {"role": "tool", "tool_call_id": "c1", "content": huge_result},
    ]
    rows = render_transcript(messages)
    assert rows == [{"role": "tool", "call_id": "c1", "name": "shell"}]


def test_find_tool_call_returns_name_args_and_result() -> None:
    messages: list[dict[str, Any]] = [
        _assistant_call("c1", "read_file", {"path": "/tmp/x"}),
        {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
    ]
    assert find_tool_call(messages, "c1") == (
        "read_file",
        {"path": "/tmp/x"},
        "file contents",
    )


def test_find_tool_call_pending_when_result_missing() -> None:
    messages = [_assistant_call("c1", "shell", {"cmd": "sleep 5"})]
    name, args, result = find_tool_call(messages, "c1")  # type: ignore[misc]
    assert (name, args) == ("shell", {"cmd": "sleep 5"})
    assert result is None


def test_find_tool_call_none_when_call_id_unknown() -> None:
    messages = [_assistant_call("c1", "shell", {"cmd": "sleep 5"})]
    assert find_tool_call(messages, "nope") is None


def test_find_tool_call_pairs_a_reused_id_with_its_own_result() -> None:
    messages: list[dict[str, Any]] = [
        _assistant_call("c1", "shell", {"cmd": "old"}),
        {"role": "tool", "tool_call_id": "c1", "content": "old result"},
        _assistant_call("c1", "read_file", {"path": "/tmp/new"}),
        {"role": "tool", "tool_call_id": "c1", "content": "new result"},
    ]
    assert find_tool_call(messages, "c1") == (
        "read_file",
        {"path": "/tmp/new"},
        "new result",
    )


def test_find_tool_call_has_no_result_when_a_reused_id_has_none_yet() -> None:
    messages: list[dict[str, Any]] = [
        _assistant_call("c1", "shell", {"cmd": "old"}),
        {"role": "tool", "tool_call_id": "c1", "content": "old result"},
        _assistant_call("c1", "read_file", {"path": "/tmp/new"}),
    ]
    assert find_tool_call(messages, "c1") == ("read_file", {"path": "/tmp/new"}, None)


def test_a_reply_that_was_sent_nowhere_is_marked() -> None:
    sent = {"role": "assistant", "content": "before"}
    unsent = {"role": "assistant", "content": "after", "unsent": True}
    assert render_transcript([sent, unsent]) == [
        {"role": "chief", "text": "before"},
        {"role": "chief", "text": "after", "unsent": True},
    ]


def test_a_saved_hook_message_is_not_an_owner_row() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": '<hook source="pkg">\nX\n</hook>', "hook": True},
        {"role": "user", "content": "hi"},
    ]

    assert render_transcript(messages) == [{"role": "owner", "text": "hi"}]


def test_a_saved_direct_message_is_a_quiet_mail_row() -> None:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": "[message m-1 from session web:alpha]\nhi\n[end message m-1]",
            MAIL_ID_KEY: "m-1",
        },
    ]

    assert render_transcript(messages) == [
        {"role": "owner", "text": "hi", "mail": "web:alpha"}
    ]


def test_a_saved_chief_notice_is_a_notice_mail_row() -> None:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": "[message m-1 from chief]\nstopped\n[end message m-1]",
            MAIL_ID_KEY: "m-1",
        },
    ]

    assert render_transcript(messages) == [
        {"role": "owner", "text": "stopped", "mail": "chief", "notice": True}
    ]


def _text_owner_call(call_id: str, text: str) -> dict[str, Any]:
    return _assistant_call(call_id, TEXT_OWNER, {"text": text})


def test_a_text_the_owner_got_is_a_chief_row() -> None:
    messages: list[dict[str, Any]] = [
        _text_owner_call("t1", "on it"),
        {"role": "tool", "tool_call_id": "t1", "content": TEXTED},
    ]
    assert render_transcript(messages) == [
        {"role": "chief", "text": "on it", "call_id": "t1"}
    ]


def test_a_text_that_failed_stays_a_tool_row() -> None:
    messages: list[dict[str, Any]] = [
        _text_owner_call("t1", "on it"),
        {"role": "tool", "tool_call_id": "t1", "content": "error: no phone"},
    ]
    assert render_transcript(messages) == [
        {"role": "tool", "call_id": "t1", "name": TEXT_OWNER}
    ]


def test_a_text_with_no_result_yet_stays_a_tool_row() -> None:
    assert render_transcript([_text_owner_call("t1", "on it")]) == [
        {"role": "tool", "call_id": "t1", "name": TEXT_OWNER}
    ]


def test_a_chief_reply_is_news() -> None:
    assert has_news([{"role": "assistant", "content": "done"}])


def test_a_text_the_owner_got_is_news() -> None:
    messages: list[dict[str, Any]] = [
        _text_owner_call("t1", "on it"),
        {"role": "tool", "tool_call_id": "t1", "content": TEXTED},
    ]
    assert has_news(messages)


def test_a_tool_only_turn_or_a_failed_text_is_not_news() -> None:
    tool_only: list[dict[str, Any]] = [
        _assistant_call("c1", "search", {}),
        {"role": "tool", "tool_call_id": "c1", "content": "[]"},
    ]
    failed_text: list[dict[str, Any]] = [
        _text_owner_call("t1", "on it"),
        {"role": "tool", "tool_call_id": "t1", "content": "error: no phone"},
    ]
    assert not has_news(tool_only)
    assert not has_news(failed_text)


def test_the_owners_own_text_is_not_news() -> None:
    assert not has_news([{"role": "user", "content": "hi"}])


def test_a_turn_that_ended_with_no_text_is_not_news() -> None:
    # the placeholder stored when the model answers nothing after its tool calls
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "read that file"},
        _assistant_call("c1", "read_file", {"path": "/tmp/x"}),
        {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        {"role": "assistant", "content": EMPTY_TURN},
    ]
    assert not has_news(messages)


def test_a_chief_text_sent_nowhere_is_not_news() -> None:
    # the owner's iMessage thread stores the closing text after the send, and no
    # send carried it, so the owner never saw it there
    messages: list[dict[str, Any]] = [
        {"role": "assistant", "content": "done", UNSENT_KEY: True},
    ]
    assert not has_news(messages)


def test_mail_and_notices_alone_are_not_news() -> None:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": "[message m-1 from session web:alpha]\nhi\n[end message m-1]",
            MAIL_ID_KEY: "m-1",
        },
    ]
    assert not has_news(messages)


def test_squad_group_context_is_not_news() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "someone said hi", GROUP_KEY: GROUP_EARLIER},
    ]
    assert not has_news(messages)
