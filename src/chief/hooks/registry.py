"""HookRegistry: package-tagged agent-loop hook registrations.

Eight kinds, each an async callable a package registers under its name:

- ``pre_turn`` ``(turn) -> str | None`` — context added to every turn, as a
  user-role block just before the user's message, never saved by default
- ``session_start`` ``(turn) -> str | None`` — context on a thread's first turn
  of each process, saved into the transcript by default

A context hook's ``preserve_message`` flag, set at registration, flips its
kind's default: a preserved block is stored as a normal transcript message
(kept across turns and restarts, compacted like any turn); an unpreserved one
is recomputed and never saved. Neither ever sits in the system message.
- ``post_turn`` ``(result, messages) -> None`` — observes a finished turn
- ``post_tool`` ``(call, result) -> Annotate | Veto | None`` — screens a tool
  result before the model sees it (:mod:`chief.hooks.posttool`)
- ``pre_tool`` ``(call, context, turn) -> Verdict | Ruling | None`` — decides
  a gray-zone call before the card (:mod:`chief.hooks.pretool`)
- ``covers`` ``(thread_key) -> bool`` — whether the package's ``pre_tool`` hook
  decides that thread's calls now, so core can say when to expect cards
- ``keeps_cards`` ``(thread_key) -> bool`` — whether the owner turned the package's
  ``pre_tool`` hook off for that very thread, so core asks before a squad takes it in
- ``session_made`` ``(new_thread, maker_thread)`` — told once an agent has made
  a new thread, so a package can give the new thread a choice it copied
- ``scope`` ``(call, context) -> str | None`` — the value an "always" rule for
  one of the package's tools is for (:mod:`chief.hooks.scope`)

A package can also register a ``tool_list`` a chat may be given, by name.

A package can also register owner slash ``command``s; boot hands them to the
:class:`chief.commands.CommandSet` (a built-in name is never replaced).
Packages register through :class:`chief.hooks.registrar.PackageHookRegistrar`.

Context hooks receive a :class:`TurnContext` (the inbound text, recent
transcript, sender, thread, channel) so they can judge relevance and gate on
who is speaking.

Read accessors return entries sorted by package name (stable), so a package's
placement in the assembled prompt is deterministic regardless of the order it
registered or was discovered in.
"""

from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

from chief.config.schema import ToolProfile
from chief.hooks.context import TurnContext, TurnResult
from chief.hooks.posttool import FailClosed, PostToolHook
from chief.hooks.pretool import (
    CoversHook,
    KeepsCardsHook,
    PreToolHook,
    SessionMadeHook,
)
from chief.hooks.scope import ScopeHook

PreTurnHook = Callable[[TurnContext], Awaitable[str | None]]
SessionStartHook = Callable[[TurnContext], Awaitable[str | None]]
PostTurnHook = Callable[[TurnResult, list[dict[str, Any]]], Awaitable[None]]
# ``(args, message) -> reply``; the message is a ``chief.adapters.base.Message``.
CommandHook = Callable[[str, Any], Awaitable[str]]
ContextHookFn = Callable[[TurnContext], Awaitable[str | None]]


class ContextHook(NamedTuple):
    """One registered context hook (``pre_turn`` or ``session_start``)."""

    package: str
    fn: ContextHookFn
    # Whether its output is saved into the transcript or recomputed each time.
    preserve_message: bool


class HookRegistry:
    """Central store of every installed package's hook registrations."""

    def __init__(self) -> None:
        """Start with no hooks registered."""
        self._pre_turn: list[ContextHook] = []
        self._session_start: list[ContextHook] = []
        self._post_turn: list[tuple[str, PostTurnHook]] = []
        self._post_tool: list[tuple[str, PostToolHook]] = []
        self._pre_tool: list[tuple[str, PreToolHook]] = []
        self._covers: list[tuple[str, CoversHook]] = []
        self._keeps_cards: list[tuple[str, KeepsCardsHook]] = []
        self._session_made: list[tuple[str, SessionMadeHook]] = []
        self._fail_closed: FailClosed | None = None
        self._scope: dict[str, ScopeHook] = {}
        self._commands: list[tuple[str, str, CommandHook]] = []
        #: The tool lists packages registered, by name; a chat may be given one.
        self.tool_lists: dict[str, ToolProfile] = {}

    def register_pre_turn(
        self, package: str, fn: PreTurnHook, *, preserve_message: bool | None = None
    ) -> None:
        """Register a ``pre_turn`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
            preserve_message: Save its output into the transcript; None takes
                the kind's default, False (recomputed every turn).
        """
        keep = False if preserve_message is None else preserve_message
        self._pre_turn.append(ContextHook(package, fn, keep))

    def register_session_start(
        self,
        package: str,
        fn: SessionStartHook,
        *,
        preserve_message: bool | None = None,
    ) -> None:
        """Register a ``session_start`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
            preserve_message: Save its output into the transcript; None takes
                the kind's default, True (a real saved message).
        """
        keep = True if preserve_message is None else preserve_message
        self._session_start.append(ContextHook(package, fn, keep))

    def register_post_turn(self, package: str, fn: PostTurnHook) -> None:
        """Register a ``post_turn`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._post_turn.append((package, fn))

    def register_post_tool(self, package: str, fn: PostToolHook) -> None:
        """Register a ``post_tool`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._post_tool.append((package, fn))

    def set_post_tool_fail_closed(self, rule: FailClosed) -> None:
        """Set the one ``post_tool`` entry whose failure withholds the result.

        Core's alone: :class:`PackageHookRegistrar` does not offer it.

        Args:
            rule: The entry and how it fails.
        """
        self._fail_closed = rule

    def post_tool_fail_closed(self) -> FailClosed | None:
        """Return the fail-closed rule, or None."""
        return self._fail_closed

    def register_pre_tool(self, package: str, fn: PreToolHook) -> None:
        """Register a ``pre_tool`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._pre_tool.append((package, fn))

    def register_covers(self, package: str, fn: CoversHook) -> None:
        """Register a ``covers`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._covers.append((package, fn))

    def register_keeps_cards(self, package: str, fn: KeepsCardsHook) -> None:
        """Register a ``keeps_cards`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._keeps_cards.append((package, fn))

    def register_session_made(self, package: str, fn: SessionMadeHook) -> None:
        """Register a ``session_made`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._session_made.append((package, fn))

    def register_scope(self, package: str, fn: ScopeHook) -> None:
        """Register a package's one ``scope`` hook; the last one wins.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._scope[package] = fn

    def register_command(self, package: str, name: str, fn: CommandHook) -> None:
        """Register an owner slash command.

        Args:
            package: Name of the contributing package.
            name: Command name, without the leading slash.
            fn: Async handler taking the argument text and the message.
        """
        self._commands.append((package, name, fn))

    def pre_turn(self) -> list[ContextHook]:
        """Return the ``pre_turn`` hooks, by package name."""
        return sorted(self._pre_turn, key=lambda entry: entry.package)

    def session_start(self) -> list[ContextHook]:
        """Return the ``session_start`` hooks, by package name."""
        return sorted(self._session_start, key=lambda entry: entry.package)

    def post_turn(self) -> list[tuple[str, PostTurnHook]]:
        """Return the ``post_turn`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._post_turn, key=lambda entry: entry[0])

    def post_tool(self) -> list[tuple[str, PostToolHook]]:
        """Return the ``post_tool`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._post_tool, key=lambda entry: entry[0])

    def pre_tool(self) -> list[tuple[str, PreToolHook]]:
        """Return the ``pre_tool`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._pre_tool, key=lambda entry: entry[0])

    def covers(self) -> list[tuple[str, CoversHook]]:
        """Return the ``covers`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._covers, key=lambda entry: entry[0])

    def session_made(self) -> list[tuple[str, SessionMadeHook]]:
        """Return the ``session_made`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._session_made, key=lambda entry: entry[0])

    def keeps_cards(self) -> list[tuple[str, KeepsCardsHook]]:
        """Return the ``keeps_cards`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._keeps_cards, key=lambda entry: entry[0])

    def scope(self, package: str) -> ScopeHook | None:
        """Return a package's ``scope`` hook, or None."""
        return self._scope.get(package)

    def commands(self) -> list[tuple[str, str, CommandHook]]:
        """Return the commands as ``(package, name, handler)``, by package name."""
        return sorted(self._commands, key=lambda entry: entry[0])
