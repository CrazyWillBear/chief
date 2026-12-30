"""A compacted transcript keeps when its kept messages were written."""

import asyncio

from chief.persistence.store import MessageStore


async def test_kept_messages_keep_their_time_and_the_note_takes_the_last_replaced(
    store: MessageStore,
) -> None:
    messages = [{"role": "user", "content": f"m{index}"} for index in range(4)]
    for message in messages:
        await store.append("cli:t", [message])
        await asyncio.sleep(0.01)
    before = await store.timed_messages("cli:t")

    note = {"role": "system", "content": "note"}
    await store.replace("cli:t", [note, messages[2], messages[3]])

    after = await store.timed_messages("cli:t")
    assert [message for _, message in after] == [note, messages[2], messages[3]]
    assert after[0][0] == before[1][0]
    assert after[1][0] == before[2][0]
    assert after[2][0] == before[3][0]


async def test_a_replace_that_changes_nothing_keeps_every_time(
    store: MessageStore,
) -> None:
    messages = [{"role": "user", "content": f"m{index}"} for index in range(2)]
    for message in messages:
        await store.append("cli:t", [message])
        await asyncio.sleep(0.01)
    before = await store.timed_messages("cli:t")

    await store.replace("cli:t", messages)

    assert await store.timed_messages("cli:t") == before
