"""Pauses for a pair of sessions that keep messaging without doing anything else.

A round is one finished turn of each session in the pair. It is empty when a
message passed between the two since the last round (a ``send_msg`` to the
other, or a group chat post that woke the other) and every turn of both was
talk only: a ``send_msg`` or a ``squad_post``, nothing else. Any other tool in
either session, or anything the owner typed into either, makes the round busy
and breaks the row. After ``EMPTY_ROUNDS`` empty rounds in a row, the pair is
paused until the owner resumes it. In memory only: a restart clears every pause.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

EMPTY_ROUNDS = 10
TALK = frozenset({"send_msg", "squad_post"})


@dataclass
class _Pair:
    streak: int = 0
    paused: bool = False
    sent: bool = False  # a message passed since the last round
    busy: bool = False  # work or owner input since the last round
    done: set[str] = field(default_factory=set)  # threads that ended a turn


class Pauses:
    """Counts empty rounds per pair of sessions and pauses the stuck ones."""

    def __init__(self, on_pause: Callable[[str, str], Awaitable[None]]) -> None:
        """Start with no pairs.

        Args:
            on_pause: Told once per pause, with the pair's two thread keys.
        """
        self._on_pause = on_pause
        self._pairs: dict[frozenset[str], _Pair] = {}

    def sent(self, a: str, b: str) -> None:
        """Note a message that passed between two sessions, for their next round."""
        self._pairs.setdefault(frozenset({a, b}), _Pair()).sent = True

    def owner_spoke(self, thread_key: str) -> None:
        """Note owner input into a session, which makes its pairs' rounds busy."""
        for key, pair in self._pairs.items():
            if thread_key in key and not pair.paused:
                pair.busy = True

    def forget(self, thread_key: str) -> None:
        """Drop every pair a session is in, when it is cleared or deleted."""
        self._pairs = {k: v for k, v in self._pairs.items() if thread_key not in k}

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
        self._pairs[frozenset({a, b})] = _Pair()
        return True

    async def record_turn(self, thread_key: str, tools: tuple[str, ...]) -> None:
        """Count one finished turn of a session against each pair it is in.

        Args:
            thread_key: The session whose turn ended.
            tools: The names of the turn's tool calls.
        """
        newly_paused: list[frozenset[str]] = []
        for key, pair in list(self._pairs.items()):
            if thread_key not in key or pair.paused:
                continue
            if any(name not in TALK for name in tools):
                pair.busy = True
            pair.done.add(thread_key)
            if len(pair.done) < 2:
                continue
            empty = pair.sent and not pair.busy
            pair.streak = pair.streak + 1 if empty else 0
            pair.sent = pair.busy = False
            pair.done.clear()
            if pair.streak >= EMPTY_ROUNDS:
                pair.paused = True
                newly_paused.append(key)
        for key in newly_paused:
            first, second = sorted(key)
            await self._on_pause(first, second)
