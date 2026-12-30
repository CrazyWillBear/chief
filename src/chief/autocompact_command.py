"""``/autocompact``: one chat's compaction limit, or the default for all."""

import re

from chief.adapters.base import OWNER, Message
from chief.agent.compaction import DEFAULT_LIMIT_TOKENS, DEFAULT_RATIO, Limit
from chief.agent.manager import SessionManager
from chief.config import load_config
from chief.idle_commands import save_compaction

USAGE = (
    "usage: /autocompact [amount] or /autocompact default [amount | clear]; "
    "amounts like 100, 100k or 1m tokens"
)
NOT_CONFIGURED = "compaction is not configured"
OWNER_ONLY = "error: only the owner can change the compaction limit."
SOURCES = {
    "chat": "set for this chat",
    "default": "the default",
    "ratio": "from compaction.ratio",
}
_AMOUNT = re.compile(r"(\d{1,12})([km]?)")


def parse_tokens(text: str) -> int | None:
    """Read ``100``, ``100k`` or ``1m`` as a token count.

    A bare number under 10,000 means thousands, so ``100`` is 100k.

    Returns:
        The token count, or None if the text is none of these.
    """
    if (match := _AMOUNT.fullmatch(text.strip().lower())) is None:
        return None
    number, unit = int(match[1]), match[2]
    if unit == "m":
        return number * 1_000_000
    if unit == "k" or (not unit and number < 10_000):
        return number * 1000
    return number


def _format(n: int) -> str:
    """Show a token count as ``100k`` when it is whole thousands, else with commas."""
    return f"{n // 1000}k" if n and n % 1000 == 0 else f"{n:,}"


def _explain(asked: int | None, limit: Limit) -> str:
    """Say why the asked number is not the one used; nothing when it is."""
    if asked is None:
        return ""
    note = ""
    if asked < limit.floor:
        note = (
            f" {_format(asked)} is too small: this chat's instructions, tools and "
            f"kept messages need at least {_format(limit.floor)}."
        )
    if (raised := max(asked, limit.floor)) > limit.safe:
        note += (
            f" {_format(raised)} is above 80% of the window, "
            f"so {_format(limit.safe)} is used."
        )
    return note


class AutocompactCommand:
    """Reads and sets the compaction limit: one chat's, or the default for all."""

    def __init__(self, manager: SessionManager) -> None:
        """Bind the command to the manager that owns the chats' sessions.

        Args:
            manager: Source of each chat's session, its settings and the chat list.
        """
        self._manager = manager

    async def handle(self, args: str, message: Message) -> str:
        """Run ``/autocompact [amount | default [amount | clear]]``.

        Args:
            args: The argument text.
            message: The command message; its chat is the one acted on.

        Returns:
            The reply for the sender.
        """
        words = args.lower().split()
        if not words:
            return await self._status(message)
        if words[0] == "default":
            return await self._default(words[1:], message)
        if len(words) == 1 and (tokens := parse_tokens(words[0])) is not None:
            return await self._chat(tokens, message)
        return USAGE

    async def _status(self, message: Message) -> str:
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        used, limit = measured
        return (
            f"Compacts at {_format(limit.tokens)} tokens, {SOURCES[limit.source]}. "
            f"This chat is at {_format(used)}."
        ) + _explain(limit.asked, limit)

    async def _chat(self, tokens: int | None, message: Message) -> str:
        """Set this chat's limit, or with None let it follow the default again."""
        if message.sender != OWNER:
            return OWNER_ONLY
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        if tokens is not None and tokens < measured[1].floor:
            return _too_small(measured[1])
        try:
            await self._manager.set_autocompact(
                message.thread_key, message.channel, tokens
            )
        except OSError as error:
            return f"could not save this chat's setting, nothing changed: {error}"
        lead = (
            "This chat now follows the default."
            if tokens is None
            else f"This chat is now shortened at {_format(tokens)} tokens."
        )
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        _, limit = measured
        return lead + _explain(limit.asked, limit)

    async def _default(self, words: list[str], message: Message) -> str:
        if not words:
            return await self._chat(None, message)
        if words == ["clear"]:
            return await self._set_default(None, message)
        if len(words) == 1 and (tokens := parse_tokens(words[0])) is not None:
            return await self._set_default(tokens, message)
        return USAGE

    async def _set_default(self, tokens: int | None, message: Message) -> str:
        """Save the default in config.yaml and live, or with None clear it."""
        if message.sender != OWNER:
            return OWNER_ONLY
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        if tokens is not None and tokens < measured[1].floor:
            return _too_small(measured[1])
        saved = tokens or 0  # 0 in config.yaml means no number is set
        if (error := save_compaction("limit_tokens", saved)) is not None:
            return error
        self._manager.set_default_autocompact(saved)
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        _, limit = measured
        asked = tokens
        if tokens is not None:
            lead = f"Default limit is now {_format(tokens)} tokens."
        elif (by_ratio := _ratio_tokens(limit)) is not None:
            lead = (
                f"Default limit now comes from compaction.ratio: {_format(by_ratio)} "
                "tokens for this chat's window."
            )
        else:
            asked = limit.asked if limit.source == "default" else None
            lead = (
                "Default limit is now the built-in "
                f"{_format(DEFAULT_LIMIT_TOKENS)} tokens."
            )
        return f"{lead} {await self._own_count()}" + _explain(asked, limit)

    async def _own_count(self) -> str:
        rows = await self._manager.list_sessions()
        own = sum(
            self._manager.files.autocompact(row["thread"]) is not None for row in rows
        )
        return f"{own} of {len(rows)} chats keep their own."

    async def _usage(self, message: Message) -> tuple[int, Limit] | None:
        session = await self._manager.get_or_create(message.thread_key, message.channel)
        return await session.usage()


def _too_small(limit: Limit) -> str:
    return (
        "error: the smallest limit that works for this chat is "
        f"{_format(limit.floor)}; nothing changed."
    )


def _ratio_tokens(limit: Limit) -> int | None:
    """The default ``compaction.ratio`` gives while no number is set, if it decides."""
    if limit.source != "chat":
        return limit.tokens if limit.source == "ratio" else None
    # The chat's own number hides the default, so the ratio is read from config.yaml.
    ratio = load_config().compaction_ratio
    return None if ratio == DEFAULT_RATIO else int(ratio * limit.window)
