"""Who gave a turn its work: the owner or not, from the messages of its span."""

from typing import Any

from chief.adapters.base import OWNER, SYSTEM
from chief.agent.activity import read_activity, typed_by_owner
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY
from chief.provider.images import (
    GROUP_KEY,
    GROUP_NEW,
    HOOK_KEY,
    INJECTED_KEY,
    MAIL_ID_KEY,
    SYNTHETIC_KEY,
)

OPENER = {"role": "user", "content": "go", SENDER_KEY: OWNER}
MAIL = {"role": "user", "content": "hi", SENDER_KEY: "chief-main", MAIL_ID_KEY: "m"}
CALLS = {
    "role": "assistant",
    "content": "",
    "tool_calls": [{"id": "c", "function": {"name": "shell", "arguments": "{}"}}],
}
RESULT = {"role": "tool", "tool_call_id": "c", "content": "ok"}
CLOSING = {"role": "assistant", "content": "done"}


def joined(text: str, **extra: Any) -> dict[str, Any]:
    """A message that joins a running turn, as an inbox offers it."""
    return {"role": "user", "content": text, INJECTED_KEY: True, **extra}


def test_the_owners_text_gives_the_work() -> None:
    assert typed_by_owner([OPENER, CALLS, RESULT])


def test_mail_that_opens_a_turn_gives_it_away() -> None:
    assert not typed_by_owner([MAIL, CALLS, RESULT])


def test_mail_that_joins_after_the_owner_takes_the_work_away() -> None:
    assert not typed_by_owner(
        [OPENER, CALLS, RESULT, joined("hi", **{MAIL_ID_KEY: "m"})]
    )


def test_the_owner_joining_after_mail_takes_the_work_back() -> None:
    assert typed_by_owner([MAIL, CALLS, RESULT, joined("stop", **{SENDER_KEY: OWNER})])


def test_the_owner_typing_as_mail_is_not_the_owner_typing() -> None:
    owners_mail = {**OPENER, MAIL_ID_KEY: "m"}
    assert not typed_by_owner([owners_mail, CALLS, RESULT])


def test_notes_posts_outcomes_subagents_and_resumes_change_nothing() -> None:
    span = [
        OPENER,
        CALLS,
        RESULT,
        {"role": "user", "content": "tasks", INJECTED_KEY: True, HOOK_KEY: True},
        {
            "role": "user",
            "content": "post",
            SENDER_KEY: "lead",
            MAIL_ID_KEY: "p",
            GROUP_KEY: GROUP_NEW,
        },
        {"role": "assistant", "content": "", SYNTHETIC_KEY: "approval #1 → allow"},
        {"role": "tool", "tool_call_id": "s", "content": "ok"},
        joined("subagent result", **{SENDER_KEY: "agent"}),
        {"role": "user", "content": "[chief restarted]", SENDER_KEY: SYSTEM},
        CALLS,
        RESULT,
    ]
    assert typed_by_owner(span)


def test_a_span_with_none_of_them_is_not_the_owners() -> None:
    assert not typed_by_owner([joined("note", **{HOOK_KEY: True}), CALLS, RESULT])


async def test_the_transcript_says_what_the_span_says(store: MessageStore) -> None:
    key = "web:member"
    await store.append(key, [OPENER, CALLS, RESULT, CLOSING])
    await store.append(key, [MAIL, CALLS, RESULT])
    activity = await read_activity(store, key)
    assert activity.worked is not None and not activity.typed
    rows = await store.timed_messages(key)
    assert typed_by_owner(m for _, m in rows[-3:]) == activity.typed


async def test_a_new_turn_after_a_closing_line_starts_its_own_span(
    store: MessageStore,
) -> None:
    key = "web:member"
    await store.append(key, [OPENER, CALLS, RESULT, CLOSING, MAIL, CALLS, RESULT])
    assert not (await read_activity(store, key)).typed
