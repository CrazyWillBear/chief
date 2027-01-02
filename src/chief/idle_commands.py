"""``/idle-compact``: when a thread compacts itself after sitting idle.

The owner-facing half of :mod:`chief.agent.idle_compact`. A thread's own setting
(``/idle-compact on|<duration>|off|clear``) beats the global one
(``/idle-compact global ...``), which is written to ``config.yaml`` so it
survives a restart as well as taking effect on the running service.
"""

import re
from datetime import UTC, datetime
from math import ceil

from chief.adapters.base import Message
from chief.agent.idle_compact import CHECK_SECONDS, IdleCompactService
from chief.agent.manager import SessionManager
from chief.config import ConfigError, merge_config
from chief.persistence.settings import IdleState
from chief.persistence.store import MessageStore

NOT_SAVED = "could not save to config.yaml, nothing changed"
_DURATION = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
_HINT = " — a duration is like 30m, 2h or 1h30m, at least 1m"
THREAD_USAGE = "usage: /idle-compact [on|<duration>|off|clear]" + _HINT
GLOBAL_USAGE = "usage: /idle-compact global [on|<duration>|off] [override]" + _HINT
WARNING = (
    "warning: every idle thread will compact, group chats and subagents, cli and "
    "cron threads included; /idle-compact off in a thread exempts it"
)


def parse_duration(text: str) -> int | None:
    """Read a duration such as ``90s``, ``30m``, ``2h`` or ``1h30m``.

    Args:
        text: The words the owner typed.

    Returns:
        The seconds, or None if it is not a duration or is under a minute.
    """
    found = _DURATION.fullmatch(text.lower())
    if not text or found is None:
        return None
    hours, minutes, seconds = (int(part or 0) for part in found.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total if total >= CHECK_SECONDS else None


def format_duration(seconds: int) -> str:
    """Write seconds the way :func:`parse_duration` reads them.

    Args:
        seconds: A positive number of seconds.

    Returns:
        For example ``1h30m``.
    """
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = ((hours, "h"), (minutes, "m"), (secs, "s"))
    return "".join(f"{n}{unit}" for n, unit in parts if n)


def _label(seconds: int) -> str:
    return format_duration(seconds) if seconds else "off"


def _timer(state: IdleState | None, limit: int) -> str:
    """Say where a thread's idle stretch stands against its limit."""
    if state is None or state.last_turn_at is None:
        return " — starts after its next turn"
    if state.compacted:
        return " — already compacted, waits for the next turn"
    left = limit - (datetime.now(UTC) - state.last_turn_at).total_seconds()
    if left <= 0:
        return " — due, compacts at the next check"
    return f" — compacts in {format_duration(ceil(left / 60) * 60)}"


def save_compaction(key: str, value: int | float) -> str | None:
    """Write one ``compaction`` key to config.yaml.

    Returns:
        An error reply when config.yaml cannot be saved, in which case nothing
        changed; otherwise None.
    """
    try:
        merge_config({"compaction": {key: value}})
    except (ConfigError, OSError) as error:
        return f"{NOT_SAVED}: {error}"
    return None


class IdleCompactCommand:
    """Reads and sets idle compaction, for one thread or for all."""

    def __init__(
        self,
        service: IdleCompactService,
        manager: SessionManager,
        store: MessageStore,
        default_s: int,
    ) -> None:
        """Bind the command to the service it controls.

        Args:
            service: The running service; the global setting is its live value.
            manager: Registers a thread that has no row yet.
            store: Holds each thread's own setting.
            default_s: What ``on`` means, in seconds.
        """
        self._service = service
        self._manager = manager
        self._store = store
        self._default_s = default_s

    def set_default(self, seconds: int) -> None:
        """Change what ``on`` means.

        Args:
            seconds: The idle limit.
        """
        self._default_s = seconds

    async def handle(self, args: str, message: Message) -> str:
        """Run ``/idle-compact [global] ...``.

        Args:
            args: The argument text.
            message: The command message; its thread is the one acted on.

        Returns:
            The reply for the owner.
        """
        words = args.lower().split()
        if words[:1] == ["global"]:
            return await self._global(words[1:])
        return await self._thread(message, words)

    def _seconds(self, word: str) -> int | None:
        """Read ``on``, ``off`` or a duration; None if it is none of them."""
        if word in ("on", "off"):
            return self._default_s if word == "on" else 0
        return parse_duration(word)

    async def _thread(self, message: Message, words: list[str]) -> str:
        thread = message.thread_key
        if words:
            seconds = self._seconds(words[0]) if len(words) == 1 else None
            if words != ["clear"] and seconds is None:
                return THREAD_USAGE
            # A new thread has no row yet, and a setting needs one.
            await self._manager.create(thread, message.channel)
            await self._store.set_idle_compact_s(thread, seconds)
        state = await self._store.idle_state(thread)
        own = state.setting if state else None
        limit = self._service.global_s if own is None else own
        source = "global" if own is None else "this thread"
        line = f"idle compact: {_label(limit)} ({source})"
        return line + _timer(state, limit) if limit else line

    async def _global(self, words: list[str]) -> str:
        if not words:
            lines = [f"idle compact is {_label(self._service.global_s)} globally"]
            return "\n".join(lines + await self._pinned())
        seconds = self._seconds(words[0])
        override = words[1:] == ["override"]
        if seconds is None or (words[1:] and not override):
            return GLOBAL_USAGE
        if (error := self._save(seconds)) is not None:
            return error
        lines = [f"idle compact is now {_label(seconds)} globally"]
        if seconds:
            lines.append(WARNING)
        if not override:
            return "\n".join(lines + await self._pinned())
        wiped = sorted(await self._store.idle_pins())
        await self._store.clear_idle_pins()
        if wiped:
            lines.append("cleared session overrides: " + ", ".join(wiped))
        return "\n".join(lines)

    async def _pinned(self) -> list[str]:
        """One line per setting that some threads have pinned for themselves."""
        pins = await self._store.idle_pins()
        lines = []
        for seconds in sorted(set(pins.values())):
            names = ", ".join(sorted(k for k, v in pins.items() if v == seconds))
            kind = f"on {format_duration(seconds)}" if seconds else "off"
            lines.append(f"still {kind}: {names}")
        return lines

    def _save(self, seconds: int) -> str | None:
        """Write the global limit to config.yaml, then to the live service.

        Returns:
            An error reply when it cannot be saved, in which case nothing
            changed; otherwise None.
        """
        if (error := save_compaction("idle_global_s", seconds)) is not None:
            return error
        self._service.global_s = seconds
        return None
