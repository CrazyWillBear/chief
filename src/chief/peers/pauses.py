"""Pauses for a pair of sessions that keep messaging without doing anything else.

A round is one completed turn of each session in the pair. It is empty when a
session's turn used no tool at all, or when neither session used a tool other
than ``send_msg`` to the other. After ``EMPTY_ROUNDS`` empty rounds in a row,
the pair is paused until the owner resumes it. An owner message resets the count.
In memory only: a restart clears every pause.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

EMPTY_ROUNDS = 10
SEND = "send_msg"

# A turn's tool calls as (tool name, its "to" argument), and whether the owner
# typed into the turn.
Calls = tuple[tuple[str, str], ...]


@dataclass
class _Pair:
    streak: int = 0
    paused: bool = False
    pending: dict[str, tuple[Calls, bool]] = field(default_factory=dict)


def _productive(calls: Calls, partner: str) -> bool:
    return any(name != SEND or to != partner for name, to in calls)


class Pauses:
    """Counts empty rounds per pair of sessions and pauses the stuck ones."""

    def __init__(self, on_pause: Callable[[str, str], Awaitable[None]]) -> None:
        """Start with no pairs.

        Args:
            on_pause: Told once per pause, with the pair's two thread keys.
        """
        self._on_pause = on_pause
        self._pairs: dict[frozenset[str], _Pair] = {}

    def note(self, a: str, b: str) -> None:
        """Start counting a pair, once one of its sessions has messaged the other."""
        self._pairs.setdefault(frozenset({a, b}), _Pair())

    def paused(self, a: str, b: str) -> bool:
        """Whether the pair is paused."""
        pair = self._pairs.get(frozenset({a, b}))
        return pair is not None and pair.paused

    def paused_pairs(self) -> list[tuple[str, str]]:
        """Every paused pair, each as its two thread keys in sorted order."""
        pairs = []
        for key, pair in self._pairs.items():
            if pair.paused:
                first, second = sorted(key)
                pairs.append((first, second))
        return pairs

    def resume(self, a: str, b: str) -> bool:
        """Lift the pause and start the count again; False when not paused."""
        pair = self._pairs.get(frozenset({a, b}))
        if pair is None or not pair.paused:
            return False
        pair.paused, pair.streak = False, 0
        pair.pending.clear()
        return True

    async def record_turn(self, thread_key: str, calls: Calls, owner: bool) -> None:
        """Count one completed turn of a session against each pair it is in.

        Args:
            thread_key: The session whose turn ended.
            calls: The turn's tool calls.
            owner: Whether the owner typed into the turn.
        """
        newly_paused: list[frozenset[str]] = []
        for key, pair in list(self._pairs.items()):
            if thread_key not in key or pair.paused:
                continue
            pair.pending[thread_key] = (calls, owner)
            if len(pair.pending) < 2:
                continue
            (a, (calls_a, owner_a)), (b, (calls_b, owner_b)) = pair.pending.items()
            pair.pending.clear()
            if owner_a or owner_b:
                pair.streak = 0
            elif (
                not calls_a
                or not calls_b
                or not (_productive(calls_a, b) or _productive(calls_b, a))
            ):
                pair.streak += 1
            else:
                pair.streak = 0
            if pair.streak >= EMPTY_ROUNDS:
                pair.paused = True
                newly_paused.append(key)
        for key in newly_paused:
            first, second = sorted(key)
            await self._on_pause(first, second)
