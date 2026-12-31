"""The wake limit's count: a queued wake counts once, and its start frees the pair."""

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
    # admit and started keep their state in memory; the store and manager serve
    # only the timer, which these tests never run.
    return WakeLimit(
        cast(MessageStore, None),
        cast(SessionManager, None),
        per_hour,
        lambda *_: None,
        lambda *_: False,
        clock=lambda: 0.0,
    )


def test_a_queued_wake_counts_once_and_its_start_frees_the_pair() -> None:
    limit = _limit(2)
    assert limit.admit(MEMBER, LEAD)  # the first wake, counted
    assert limit.admit(MEMBER, LEAD)  # queued: no second count
    limit.started(LEAD, MEMBER)
    assert limit.admit(MEMBER, LEAD)  # the second wake, counted
    limit.started(LEAD, MEMBER)
    assert not limit.admit(MEMBER, LEAD)  # two wakes in the hour: held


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
    woken: list[tuple[str, str, str]] = []
    limit = WakeLimit(
        cast(MessageStore, store),
        cast(SessionManager, manager),
        1,
        lambda *args: woken.append(args),
        lambda *_: False,
        clock=lambda: now[0],
    )
    assert limit.admit(MEMBER, LEAD)
    limit.started(LEAD, MEMBER)
    assert not limit.admit(MEMBER, LEAD)  # the hour's one wake is used: held
    now[0] = 3600.0
    with pytest.raises(OSError):
        await limit.tick()  # the read fails, so the held mail is not released yet
    await limit.tick()
    assert woken == [("web", LEAD, "m1")]
