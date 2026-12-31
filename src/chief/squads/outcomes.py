"""What came of a squad change, for whoever reports it."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # seats.py returns a Deletion
    from chief.squads.seats import Seat


@dataclass(frozen=True)
class LeaderChange:
    """A new leader, and whether the old one stayed on as a member."""

    seat: "Seat"
    old_leader: str
    old_leader_stays: bool


@dataclass(frozen=True)
class Deletion:
    """The sessions deleted with a squad, those too busy to be, and the guarded."""

    sessions: list[str]
    kept: list[str]
    shielded: list[str] = field(default_factory=list)
    schedules: list[str] = field(default_factory=list)
