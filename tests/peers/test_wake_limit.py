"""The wake limit's own count, release and list of what waits."""

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from chief.agent.manager import SessionManager
from chief.peers.wake_limit import WakeLimit
from chief.persistence.models import PeerMessageRow
from chief.persistence.store import MessageStore

LEAD = "web:lead"
MEMBER = "imessage:member"


def _limit(per_hour: int) -> WakeLimit:
    # The count is kept in memory; the store and manager serve only the timer and
    # the list of what waits.
    return WakeLimit(
        cast(MessageStore, None),
        cast(SessionManager, None),
        per_hour,
        lambda *_: None,
        lambda *_: False,
        clock=lambda: 0.0,
    )


def test_unread_mail_counts_once_and_reading_it_frees_the_pair() -> None:
    limit = _limit(2)
    assert limit.admit(MEMBER, LEAD)  # the first wake, counted
    assert limit.admit(MEMBER, LEAD)  # still unread: no second count
    limit.drained("web:other")  # another reader's turn changes nothing
    assert limit.admit(MEMBER, LEAD)
    limit.drained(LEAD)
    assert limit.admit(MEMBER, LEAD)  # the second wake, counted
    limit.ended(LEAD, MEMBER)  # it read nothing: the next mail counts all the same
    assert not limit.admit(MEMBER, LEAD)  # two wakes in the hour: held


async def test_waiting_asks_the_squads_once_for_each_sender_at_its_limit() -> None:
    store = AsyncMock()
    store.unread_threads.return_value = [(LEAD, "web")]
    senders = [MEMBER] * 40 + ["web:quiet"] * 40
    store.unread_mail.return_value = [
        PeerMessageRow(id=f"m{n}", sender=sender, recipient=LEAD)
        for n, sender in enumerate(senders)
    ]
    manager = MagicMock()
    manager.squads.limits_wake = AsyncMock(return_value=True)
    limit = WakeLimit(
        cast(MessageStore, store),
        cast(SessionManager, manager),
        1,
        lambda *_: None,
        lambda *_: False,
        clock=lambda: 0.0,
    )
    assert await limit.waiting() == {}
    store.unread_threads.assert_not_awaited()  # no one is at a limit
    limit.admit(MEMBER, LEAD)
    assert await limit.waiting() == {LEAD: [MEMBER]}
    manager.squads.limits_wake.assert_awaited_once_with(MEMBER, LEAD)


async def test_a_release_whose_read_fails_is_retried() -> None:
    now = [0.0]
    store = AsyncMock()
    store.unread_mail.side_effect = [
        OSError("db"),
        [PeerMessageRow(id="m1", sender=MEMBER, recipient=LEAD)],
    ]
    store.channel.return_value = "web"
    manager = MagicMock()
    manager.busy_threads.return_value = frozenset()
    manager.squads.limits_wake = AsyncMock(return_value=True)
    woken: list[tuple[str, str, str, str | None]] = []
    limit = WakeLimit(
        cast(MessageStore, store),
        cast(SessionManager, manager),
        1,
        lambda *args: woken.append(args),
        lambda *_: False,
        clock=lambda: now[0],
    )
    assert limit.admit(MEMBER, LEAD)
    limit.drained(LEAD)
    assert not limit.admit(MEMBER, LEAD)  # the hour's one wake is used: held
    now[0] = 3600.0
    with pytest.raises(OSError):
        await limit.tick()  # the read fails, so the held mail is not released yet
    await limit.tick()
    assert woken == [("web", LEAD, "m1", MEMBER)]
