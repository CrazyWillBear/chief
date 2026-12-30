"""Who last gave a thread its work: the owner's text, or mail, from its messages."""

from typing import Any

from chief.adapters.base import OWNER, PEER, SYSTEM
from chief.agent.activity import gives_work, read_activity, typed_by_owner
from chief.agent.inbox import mail_message
from chief.persistence.models import PeerMessageRow
from chief.persistence.store import MessageStore
from chief.provider.base import SENDER_KEY
from chief.provider.images import (
    GROUP_EARLIER,
    GROUP_KEY,
    GROUP_NEW,
    HOOK_KEY,
    INJECTED_KEY,
    MAIL_ID_KEY,
    NOTE_KEY,
    NOTICE_KEY,
    SYNTHETIC_KEY,
)

OWNERS_TEXT: dict[str, Any] = {"role": "user", "content": "go", SENDER_KEY: OWNER}
MAIL: dict[str, Any] = {
    "role": "user",
    "content": "hi",
    SENDER_KEY: "web:lead",
    MAIL_ID_KEY: "m",
}
NOTE: dict[str, Any] = {
    "role": "user",
    "content": "a note",
    SENDER_KEY: PEER,
    MAIL_ID_KEY: "n",
    NOTE_KEY: True,
}
CALLS: dict[str, Any] = {
    "role": "assistant",
    "content": "",
    "tool_calls": [{"id": "c", "function": {"name": "shell", "arguments": "{}"}}],
}
RESULT: dict[str, Any] = {"role": "tool", "tool_call_id": "c", "content": "ok"}
CLOSING: dict[str, Any] = {"role": "assistant", "content": "waiting for approval"}
OUTCOME: dict[str, Any] = {
    "role": "assistant",
    "content": "",
    SYNTHETIC_KEY: "approval #1 → allow",
}


def test_the_owners_text_gives_the_work() -> None:
    assert gives_work(OWNERS_TEXT) is True


def test_mail_gives_the_work_away() -> None:
    assert gives_work(MAIL) is False


def test_a_group_post_that_woke_its_reader_gives_the_work_away() -> None:
    assert gives_work({**MAIL, GROUP_KEY: GROUP_NEW}) is False


def test_an_owners_group_post_that_woke_a_reader_gives_the_owner_the_work() -> None:
    owners_post = {**OWNERS_TEXT, MAIL_ID_KEY: "m", GROUP_KEY: GROUP_NEW}
    assert gives_work(owners_post) is True


def test_group_context_gives_nothing() -> None:
    assert gives_work({**MAIL, GROUP_KEY: GROUP_EARLIER}) is None


def test_the_owners_mail_is_mail_not_the_owner_typing() -> None:
    assert gives_work({**OWNERS_TEXT, MAIL_ID_KEY: "m"}) is False


def test_notes_hooks_outcomes_subagent_results_and_resumes_give_nothing() -> None:
    given = [
        NOTE,
        {"role": "user", "content": "tasks", HOOK_KEY: True, INJECTED_KEY: True},
        OUTCOME,
        {"role": "tool", "tool_call_id": "s", "content": "ok"},
        {"role": "user", "content": "sub", INJECTED_KEY: True, SENDER_KEY: "agent"},
        {"role": "user", "content": "[chief restarted]", SENDER_KEY: SYSTEM},
        CALLS,
        CLOSING,
    ]
    assert [gives_work(message) for message in given] == [None] * len(given)


def test_a_mail_row_stored_as_a_note_gives_nothing() -> None:
    row = PeerMessageRow(
        id="n",
        sender="web:a",
        recipient="web:lead",
        text="a note",
        sender_label=PEER,
        created_at=1.0,
        wake=False,
    )
    message = mail_message(row)
    assert message[NOTE_KEY] is True
    assert gives_work(message) is None


def test_a_mail_row_that_wakes_is_mail() -> None:
    row = PeerMessageRow(
        id="m",
        sender="web:a",
        recipient="web:lead",
        text="hi",
        sender_label=PEER,
        created_at=1.0,
    )
    assert gives_work(mail_message(row)) is False


def test_the_last_giver_decides() -> None:
    assert typed_by_owner([OWNERS_TEXT, MAIL]) is False
    assert typed_by_owner([MAIL, OWNERS_TEXT, MAIL]) is False
    assert typed_by_owner([MAIL, OWNERS_TEXT]) is True
    assert typed_by_owner([]) is False


def test_what_gives_nothing_keeps_the_answer_it_had() -> None:
    quiet = [CALLS, RESULT, CLOSING, OUTCOME, NOTE]
    assert typed_by_owner(quiet, typed=True) is True
    assert typed_by_owner(quiet) is False


def test_a_closing_answer_and_its_outcome_do_not_end_the_owners_work() -> None:
    assert typed_by_owner([OWNERS_TEXT, CALLS, RESULT, CLOSING, OUTCOME, CALLS])


def test_mail_after_a_closing_answer_takes_the_work() -> None:
    assert not typed_by_owner([OWNERS_TEXT, CALLS, RESULT, CLOSING, MAIL, CALLS])


async def test_the_transcript_reads_the_last_giver_across_turns(
    store: MessageStore,
) -> None:
    key = "web:member"
    await store.append(key, [MAIL, CALLS, RESULT, CLOSING])
    await store.append(key, [OWNERS_TEXT, CALLS, RESULT, CLOSING, OUTCOME, NOTE])
    activity = await read_activity(store, key)
    assert activity.typed and activity.worked is not None


async def test_the_transcript_is_not_typed_after_mail_that_woke_the_member(
    store: MessageStore,
) -> None:
    key = "web:member"
    await store.append(key, [OWNERS_TEXT, CALLS, RESULT, CLOSING])
    await store.append(key, [MAIL, CALLS, RESULT, NOTE, CLOSING])
    assert not (await read_activity(store, key)).typed


def test_a_joined_owner_message_is_still_the_owners() -> None:
    joined = {"role": "user", "content": "stop", INJECTED_KEY: True, SENDER_KEY: OWNER}
    assert typed_by_owner([MAIL, CALLS, RESULT, joined])


async def test_a_notice_after_a_finished_turn_changes_nothing(
    store: MessageStore,
) -> None:
    key = "web:member"
    await store.append(key, [OWNERS_TEXT, CALLS, RESULT, CLOSING])
    before = await read_activity(store, key)
    await store.append(
        key, [{"role": "assistant", "content": "back up", NOTICE_KEY: True}]
    )
    assert await read_activity(store, key) == before
