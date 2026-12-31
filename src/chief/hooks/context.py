"""HookContext: the entire surface a package hook may touch.

A hook is handed exactly this — its provider, the model roster, its own sliced
config, a private data dir, a package-scoped logger, the budget, and the
classifier primitive, plus read-only facts about squads. There is deliberately
no access to sessions, the gate, or the restart: hooks contribute per-turn
context and observe finished turns, they do not steer the daemon.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chief.budget import Budget
from chief.classifiers import Classifier
from chief.provider.base import Provider, Usage


@dataclass(frozen=True)
class TurnResult:
    """Outcome of one full turn: final assistant text plus summed usage.

    Attributes:
        text: The final assistant text.
        usage: Usage summed over the turn's model calls.
        notice: Out-of-band owner message (e.g. a budget warning) the adapter
            should deliver after the reply.
        last_prompt_tokens: The last model call's reported prompt size: what
            the provider actually counted for the transcript it was sent plus
            the system prompt and tool specs (``usage`` sums every tool-loop
            call, and completion tokens include reasoning the transcript
            never keeps).
        from_host: Chief wrote ``text`` (a refusal or an error), not the model,
            so it is sent even where the model's own words are not.
        notes: What the turn's model calls found a provider refusing
            (``Completion.notes``), for the owner.
        rejected_effort: An effort level a provider refused during the turn.
    """

    text: str
    usage: Usage = Usage()
    notice: str | None = None
    last_prompt_tokens: int = 0
    from_host: bool = False
    notes: tuple[str, ...] = ()
    rejected_effort: str | None = None


@dataclass(frozen=True)
class SquadSeat:
    """The squad a thread leads or belongs to.

    Attributes:
        key: The squad's identity, never reused and kept through a rename or a
            new leader: what a package stores a squad's setting under.
        name: Its name now.
        leader: The leading thread's key now.
        origin: The chat or leader whose auto-mode setting the squad was made with.
        outside: Whether someone other than the owner is in the thread's own chat.
            A setting of the squad's never applies to such a thread.
    """

    key: str
    name: str
    leader: str
    origin: str | None = None
    outside: bool = False


async def _no_seat(thread_key: str) -> SquadSeat | None:
    return None


async def _no_instructions(thread_key: str, limit: int) -> list[dict[str, Any]]:
    return []


@dataclass(frozen=True)
class SquadFacts:
    """What core tells packages about squads; by default, that there are none.

    Attributes:
        seat: ``(thread_key)``: the thread's squad, or None.
        instructions: ``(thread_key, limit)``: the last ``lead`` messages the
            thread has read, oldest first, as its transcript held them. Read from
            the saved messages, so a compaction loses none.
    """

    seat: Callable[[str], Awaitable[SquadSeat | None]] = _no_seat
    instructions: Callable[[str, int], Awaitable[list[dict[str, Any]]]] = (
        _no_instructions
    )


NO_SQUADS = SquadFacts()


def _no_auto(thread_key: str) -> bool | None:
    return None


def _no_set_auto(thread_key: str, value: bool | None) -> None:
    raise OSError("this install keeps no per-chat settings")


def _no_with_auto() -> list[str]:
    return []


def _no_unusable(thread_key: str) -> str | None:
    return None


@dataclass(frozen=True)
class SessionFacts:
    """What core tells packages about each chat's own settings; by default, none.

    Attributes:
        auto: ``(thread_key)``: the chat's own auto-mode setting, or None when it
            has none and follows the global switch.
        set_auto: ``(thread_key, value)``: store the setting, or clear it with
            None. Raises OSError when the write fails.
        with_auto: ``()``: every chat whose file holds an auto-mode setting.
        unusable: ``(thread_key)``: why the chat's settings file cannot be
            used (its calls ask until it is fixed), or None.
    """

    auto: Callable[[str], bool | None] = _no_auto
    set_auto: Callable[[str, bool | None], None] = _no_set_auto
    with_auto: Callable[[], list[str]] = _no_with_auto
    unusable: Callable[[str], str | None] = _no_unusable


NO_SESSIONS = SessionFacts()


@dataclass(frozen=True)
class HookContext:
    """Immutable per-package handle passed to a package's ``register``.

    ``classifier`` is the same primitive monitors use. A package that needs a
    categorical judgement calls it rather than hand-rolling a ``provider``
    completion: it gets label validation, retries, and — the point — a prompt
    the owner can edit as a markdown file in the classifiers dir instead of a
    string constant buried in package code.

    ``data_dir`` is the package's scratch folder. ``private_dir`` is one the shell
    and the file tools can't reach, for what the daemon alone writes and reads
    back; it may not exist yet.
    """

    provider: Provider
    models: Mapping[str, str]
    config: Mapping[str, Any]
    data_dir: Path
    private_dir: Path
    logger: logging.Logger
    budget: Budget
    classifier: Classifier
    squads: SquadFacts = NO_SQUADS
    sessions: SessionFacts = NO_SESSIONS


@dataclass(frozen=True)
class TurnContext:
    """What a context hook sees about the turn it is contributing to.

    Built once per turn and passed to every ``pre_turn``/``session_start``
    hook. ``messages`` is the recent transcript *before* the incoming user
    turn is appended, so a hook can judge relevance against the conversation
    so far — as a model is sent it (``provider.base.for_model``): user and tool
    content lead with their arrival stamp, while ``user_text`` is the incoming
    text as written. ``sender`` is the inbound message's origin (``"owner"``,
    ``"system"`` for monitor/cron wakes, ``"peer"`` for another of the owner's
    sessions, or a stranger id) — hooks that touch private data gate on it.
    ``channel`` is None for wakes without a channel.
    ``is_group`` is True when the channel knows the conversation is a group
    chat, False for a known one-to-one chat, and None when it cannot say
    (every channel but iMessage today): treat None as unknown, never as direct.
    ``owner_only`` is True when nobody but the owner reads the chat; without
    it only the context hooks registered for other people run, whoever sent the
    message.
    """

    user_text: str
    messages: list[dict[str, Any]]
    sender: str
    thread_key: str
    channel: str | None
    is_group: bool | None = None
    owner_only: bool = False
