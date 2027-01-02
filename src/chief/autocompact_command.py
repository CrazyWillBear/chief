"""``/autocompact``: one chat's compaction limit, or the default for all."""

import re
import time

from chief.adapters.base import OWNER, Message
from chief.agent.compaction import SAFE_RATIO, Limit, limit_tokens
from chief.agent.manager import SessionManager
from chief.config import ConfigError
from chief.idle_commands import NOT_SAVED

USAGE = (
    "usage: /autocompact [amount] or /autocompact default [amount | clear]; "
    "amounts like 100, 100k or 1m tokens, or 40% or 0.4 of the window"
)
NOT_CONFIGURED = "compaction is not configured"
OWNER_ONLY = "error: only the owner can change the compaction limit."
SOURCES = {
    "chat": "set for this chat",
    "default": "the default",
    "ratio": "from compaction.ratio",
}
_AMOUNT = re.compile(r"(\d{1,12})([km]?)")
_SHARE = re.compile(r"(\d*\.\d+|\d+)(%?)")


def parse_limit(text: str) -> int | float | None:
    """Read ``100``, ``100k`` or ``1m`` as tokens, ``40%`` or ``0.4`` as a share.

    A bare number under 10,000 means thousands, so ``100`` is 100k.

    Returns:
        The tokens as an int, the share of the window as a float (at most 1.0),
        or None if the text is none of these.
    """
    text = text.strip().lower()
    if match := _AMOUNT.fullmatch(text):
        number, unit = int(match[1]), match[2]
        if unit == "m":
            return number * 1_000_000
        if unit == "k" or (not unit and number < 10_000):
            return number * 1000
        return number
    if match := _SHARE.fullmatch(text):
        share = float(match[1]) / (100 if match[2] else 1)
        if 0 < share < 1 or (match[2] and share == 1):
            return share
    return None


def _format(n: int) -> str:
    """Show a token count as ``100k`` when it is whole thousands, else with commas."""
    return f"{n // 1000}k" if n and n % 1000 == 0 else f"{n:,}"


def _percent(share: float) -> str:
    return f"{limit_text(share)} of the window"


def limit_text(setting: int | float) -> str:
    """Write a limit setting the way :func:`parse_limit` reads it.

    Args:
        setting: Tokens as an int, or a share of the window as a float.

    Returns:
        For example ``100k`` or ``40%``.
    """
    if isinstance(setting, float):
        return f"{setting * 100:g}%"
    return _format(setting).replace(",", "")


def _shown(setting: int | float, window: int) -> str:
    """Show a limit setting in tokens, after its share of the window if it is one."""
    tokens = f"{_format(limit_tokens(setting, window))} tokens"
    return f"{_percent(setting)}, {tokens}" if isinstance(setting, float) else tokens


def _explain(limit: Limit, *, known: bool) -> str:
    """Say why the asked limit is not the one used; nothing when it is."""
    if (asked := limit.asked) is None:
        return ""
    note = ""
    name = _format(asked) if limit.share is None else _percent(limit.share)
    if asked < limit.floor:
        note = (
            f" {name} is too small: this chat's instructions, tools and "
            f"kept messages need at least {_format(limit.floor)}."
        )
        name = _format(limit.floor)
    if max(asked, limit.floor) > limit.safe:
        window = "the window" if known else "the window chief assumes"
        note += f" {name} is above 95% of {window}, so {_format(limit.safe)} is used."
    return note


class LimitRefused(ValueError):
    """A limit that was not saved; the text says why."""


def lowered(
    setting: int | float | None, model: str, limit: Limit, *, known: bool
) -> tuple[int | float | None, str]:
    """Hold a setting to what ``model``, whose window ``limit`` has, can take.

    Args:
        setting: Tokens, or a share of the window.
        model: The model it is for.
        limit: A limit on that model.
        known: False when the window is only assumed: nothing is lowered then.

    Returns:
        The setting to save, and the warning when it was lowered ("" when not).
    """
    # An assumed window may be too small, so it changes nothing that is saved.
    fits = setting is None or limit_tokens(setting, limit.window) <= limit.safe
    if not known or fits:
        return setting, ""
    warning = (
        f" {model} holds {_format(limit.window)}, so this was lowered to "
        f"{_format(limit.safe)}."
    )
    return (SAFE_RATIO if isinstance(setting, float) else limit.safe), warning


async def set_chat_limit(
    manager: SessionManager, thread_key: str, channel: str, setting: int | float | None
) -> str:
    """Set one chat's limit, or with None let it follow the default again.

    Args:
        manager: Owns the chat's session and its settings.
        thread_key: The chat.
        channel: The chat's channel.
        setting: Tokens, or a share of the window (see :func:`parse_limit`).

    Returns:
        What the limit is now, for the owner. A setting above what the chat's
        model can take is saved lowered, and the text says so.

    Raises:
        LimitRefused: If it is too small to work, or could not be saved.
        ChatDeletedError: If the chat is deleted meanwhile.
    """
    # One time for both lookups: measuring waits, and a delete may run then.
    taken = time.monotonic()
    session = await manager.get_or_create(thread_key, channel, taken=taken)
    measured = await session.usage()
    if measured is None:
        raise LimitRefused(NOT_CONFIGURED)
    if (refusal := smallest_refusal(setting, measured[1])) is not None:
        raise LimitRefused(refusal)
    compactor = manager.compactor
    known = compactor is not None and await compactor.knows_window(session.model)
    setting, warning = lowered(setting, session.model, measured[1], known=known)
    try:
        await manager.set_autocompact(thread_key, channel, setting, taken=taken)
    except OSError as error:
        raise LimitRefused(
            f"could not save this chat's setting, nothing changed: {error}"
        ) from error
    measured = await session.usage()
    if measured is None:
        raise LimitRefused(NOT_CONFIGURED)
    _, limit = measured
    profile = manager.files.profile(thread_key)
    followed = f"the profile {profile}" if profile else "the default"
    lead = (
        f"This chat now follows {followed}."
        if setting is None
        else f"This chat is now shortened at {_shown(setting, limit.window)}."
    )
    return lead + warning + _explain(limit, known=known)


async def lower_default_limit(manager: SessionManager) -> str:
    """Hold the default profile's limit to what its model can take.

    For a profile that was just given a model.

    Args:
        manager: Holds the profiles and what shortens chats.

    Returns:
        The warning when the limit was lowered, or why it could not be saved;
        else "".
    """
    compactor, setting = manager.compactor, manager.defaults.spec.autocompact
    if compactor is None or not setting:
        return ""
    name, model = manager.defaults.default, manager.default_model
    _, limit = await compactor.usage([], model)
    known = await compactor.knows_window(model)
    held, warning = lowered(setting, model, limit, known=known)
    # The write goes to the default profile, which may be another one by now.
    if not warning or manager.defaults.default != name:
        return ""
    try:
        manager.change_default_profile(autocompact=held)
    except (ConfigError, OSError) as error:
        return f" {model} can't take the compaction limit, and it stays: {error}"
    return warning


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
        if len(words) == 1 and (setting := parse_limit(words[0])) is not None:
            return await self._chat(setting, message)
        return USAGE

    async def _status(self, message: Message) -> str:
        measured = await self._usage(message)
        if measured is None:
            return NOT_CONFIGURED
        used, limit = measured
        share = limit.share if limit.tokens == limit.asked else None
        shown = _shown(share or limit.tokens, limit.window)
        source = SOURCES[limit.source]
        files = self._manager.files
        # The chat's limit is its profile's when it has none of its own.
        if limit.source == "chat" and files.autocompact(message.thread_key) is None:
            source = f"from the profile {files.profile(message.thread_key)}"
        return (
            f"Compacts at {shown}, {source}. This chat is at {_format(used)}."
        ) + await self._explained(limit, message.thread_key)

    async def _chat(self, setting: int | float | None, message: Message) -> str:
        """Set this chat's limit, or with None let it follow the default again."""
        if message.sender != OWNER:
            return OWNER_ONLY
        try:
            return await set_chat_limit(
                self._manager, message.thread_key, message.channel, setting
            )
        except LimitRefused as error:
            return str(error)

    async def _default(self, words: list[str], message: Message) -> str:
        if not words:
            return await self._chat(None, message)
        if words == ["clear"]:
            return await self._set_default(None, message)
        if len(words) == 1 and (setting := parse_limit(words[0])) is not None:
            return await self._set_default(setting, message)
        return USAGE

    async def _set_default(self, setting: int | float | None, message: Message) -> str:
        """Save the default profile's limit, or with None clear it."""
        if message.sender != OWNER:
            return OWNER_ONLY
        thread, channel = message.thread_key, message.channel
        try:
            warning = await self.save_default(setting, thread, channel)
        except LimitRefused as error:
            return str(error)
        measured = await self._usage(message, own=False)
        if measured is None:
            return NOT_CONFIGURED
        _, limit = measured
        if limit.asked is None:  # no limit is set, so the ratio decides
            lead = (
                "Default limit now comes from compaction.ratio: "
                f"{_format(limit.tokens)} tokens for this chat's window."
            )
        else:
            built_in = "the built-in " if setting is None else ""
            shown = _shown(limit.share or limit.asked, limit.window)
            lead = f"Default limit is now {built_in}{shown}."
        own, chats = await self.own_count()
        counted = f"{lead} {own} of {chats} chats keep their own."
        return counted + warning + await self._explained(limit, message.thread_key)

    async def save_default(
        self, setting: int | float | None, thread: str, channel: str
    ) -> str:
        """Save the default profile's limit, or with None clear it.

        Args:
            setting: Tokens as an int, or a share of the window as a float.
            thread: The chat whose smallest workable limit it is checked against.
            channel: That chat's channel.

        Returns:
            The warning when it was saved lowered to what the default model can
            take, else "".

        Raises:
            LimitRefused: If it is too small to work, or could not be saved.
        """
        session = await self._manager.get_or_create(thread, channel)
        measured = await session.usage()
        compactor = self._manager.compactor
        if measured is None or compactor is None:
            raise LimitRefused(NOT_CONFIGURED)
        if (refusal := smallest_refusal(setting, measured[1])) is not None:
            raise LimitRefused(refusal)
        model = self._manager.default_model
        _, of_default = await compactor.usage([], model)
        known = await compactor.knows_window(model)
        setting, warning = lowered(setting, model, of_default, known=known)
        try:
            # 0 means the profile sets none.
            self._manager.change_default_profile(autocompact=setting or 0)
        except (ConfigError, OSError) as error:
            raise LimitRefused(f"{NOT_SAVED}: {error}") from error
        return warning

    async def own_count(self) -> tuple[int, int]:
        """Count the chats that don't follow the default limit, and all chats."""
        files, defaults = self._manager.files, self._manager.defaults
        rows = await self._manager.list_sessions()
        own = sum(
            defaults.limit_of(
                defaults.profile_of(files.profile(thread)), files.autocompact(thread)
            )
            != (defaults.spec.autocompact or None)
            or files.autocompact(thread) is not None
            for thread in (row["thread"] for row in rows)
        )
        return own, len(rows)

    async def _explained(self, limit: Limit, thread: str) -> str:
        """Explain a chat's limit, saying so when its window is only assumed."""
        compactor = self._manager.compactor
        model = self._manager.model_of(thread)
        known = compactor is not None and await compactor.knows_window(model)
        return _explain(limit, known=known)

    async def _usage(
        self, message: Message, *, own: bool = True
    ) -> tuple[int, Limit] | None:
        session = await self._manager.get_or_create(message.thread_key, message.channel)
        return await session.usage(own=own)


def smallest_refusal(
    setting: int | float | None, limit: Limit, name: str = "this chat"
) -> str | None:
    """Refuse a setting below the smallest that works.

    Args:
        setting: Tokens, a share of the window, or None for no setting.
        limit: The limit of the chat it is checked against.
        name: What the refusal calls that chat.

    Returns:
        The refusal, or None when the setting is fine.
    """
    if setting is None or limit_tokens(setting, limit.window) >= limit.floor:
        return None
    return (
        f"error: the smallest limit that works for {name} is "
        f"{_format(limit.floor)}; nothing changed."
    )
