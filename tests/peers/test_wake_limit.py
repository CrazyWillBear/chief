"""The wake limit's count: a queued wake counts once, and its start frees the pair."""

from typing import cast

from chief.agent.manager import SessionManager
from chief.peers.wake_limit import WakeLimit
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
