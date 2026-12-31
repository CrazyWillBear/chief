"""HookRegistry: package-tagged agent-loop hook registrations, and their facade.

Eleven kinds, each a callable a package registers under its name, all async but
``chat_tools``:

- ``pre_turn`` ``(turn) -> str | None`` — context added to every turn, as a
  user-role block just before the user's message, never saved by default
- ``session_start`` ``(turn) -> str | None`` — context on a thread's first turn
  of each process, saved into the transcript by default

A context hook's ``preserve_message`` flag, set at registration, flips its
kind's default: a preserved block is stored as a normal transcript message
(kept across turns and restarts, compacted like any turn); an unpreserved one
is recomputed and never saved. Neither ever sits in the system message.
Context hooks run in the owner's own chats alone; a ``pre_turn`` one registered
with ``other_people`` runs in the chats with other people instead, and only there.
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
- ``chat_card`` ``(thread_key, name, is_group, maker_thread) -> str | None`` — a line
  for the card that asks the owner to set up a chat with others
  (:mod:`chief.hooks.chats`)
- ``chat_ready`` ``(thread_key, name, is_group)`` — told once that chat is set up
- ``chat_tools`` ``(thread_key) -> names`` — the package's MCP tools that chat gets
  whatever permission group it is on, if it has other people in it
- ``scope`` ``(call, context) -> str | None`` — the value an "always" rule for
  one of the package's tools is for (:mod:`chief.hooks.scope`)

A package can also register a ``tool_list`` a chat may be given, by name.

A package can also register owner slash ``command``s; boot hands them to the
:class:`chief.commands.CommandSet` (a built-in name is never replaced).
Packages register through :class:`PackageHookRegistrar`.

Context hooks receive a :class:`TurnContext` (the inbound text, recent
transcript, sender, thread, channel) so they can judge relevance and gate on
who is speaking.

Read accessors return entries sorted by package name (stable), so a package's
placement in the assembled prompt is deterministic regardless of the order it
registered or was discovered in.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, overload

from chief.config.schema import ToolProfile
from chief.hooks.chats import ChatCardHook, ChatReadyHook, ChatToolsHook
from chief.hooks.context import TurnContext, TurnResult
from chief.hooks.posttool import FailClosed, PostToolHook
from chief.hooks.pretool import (
    CoversHook,
    KeepsCardsHook,
    PreToolHook,
    SessionMadeHook,
)
from chief.hooks.scope import ScopeHook

logger = logging.getLogger(__name__)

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
    # Whether it runs in chats with other people, and only those, instead of in
    # the owner's own.
    other_people: bool = False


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
        self._chat_card: list[tuple[str, ChatCardHook]] = []
        self._chat_ready: list[tuple[str, ChatReadyHook]] = []
        self._chat_tools: list[tuple[str, ChatToolsHook]] = []
        self._fail_closed: FailClosed | None = None
        self._scope: dict[str, ScopeHook] = {}
        self._commands: list[tuple[str, str, CommandHook]] = []
        #: The permission groups packages registered, by name.
        self.tool_lists: dict[str, ToolProfile] = {}

    def register_pre_turn(
        self,
        package: str,
        fn: PreTurnHook,
        *,
        preserve_message: bool | None = None,
        other_people: bool = False,
    ) -> None:
        """Register a ``pre_turn`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
            preserve_message: Save its output into the transcript; None takes
                the kind's default, False (recomputed every turn).
            other_people: Run it in chats with other people, and only there,
                instead of in the owner's own.
        """
        keep = False if preserve_message is None else preserve_message
        self._pre_turn.append(ContextHook(package, fn, keep, other_people))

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

    def register_chat_card(self, package: str, fn: ChatCardHook) -> None:
        """Register a ``chat_card`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._chat_card.append((package, fn))

    def register_chat_ready(self, package: str, fn: ChatReadyHook) -> None:
        """Register a ``chat_ready`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._chat_ready.append((package, fn))

    def register_chat_tools(self, package: str, fn: ChatToolsHook) -> None:
        """Register a ``chat_tools`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._chat_tools.append((package, fn))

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

    def chat_card(self) -> list[tuple[str, ChatCardHook]]:
        """Return the ``chat_card`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._chat_card, key=lambda entry: entry[0])

    def chat_ready(self) -> list[tuple[str, ChatReadyHook]]:
        """Return the ``chat_ready`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._chat_ready, key=lambda entry: entry[0])

    def chat_tools(self, thread_key: str) -> frozenset[str]:
        """Return the MCP tools packages give a chat with other people.

        Args:
            thread_key: The chat; a hook that fails for it gives it nothing.
        """
        names: set[str] = set()
        for package, fn in self._chat_tools:
            try:
                names.update(fn(thread_key))
            except Exception:
                logger.error("chat_tools hook %r failed", package, exc_info=True)
        return frozenset(names)

    def keeps_cards(self) -> list[tuple[str, KeepsCardsHook]]:
        """Return the ``keeps_cards`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._keeps_cards, key=lambda entry: entry[0])

    def scope(self, package: str) -> ScopeHook | None:
        """Return a package's ``scope`` hook, or None."""
        return self._scope.get(package)

    def commands(self) -> list[tuple[str, str, CommandHook]]:
        """Return the commands as ``(package, name, handler)``, by package name."""
        return sorted(self._commands, key=lambda entry: entry[0])


class PackageHookRegistrar:
    """Per-package facade handed to a package's ``register(context, hooks)``.

    Its decorator-style methods tag every registration with the package name,
    so the registry can attribute and order contributions. Each returns the
    function it was given, so ``@hooks.pre_turn`` reads as a decorator. The
    context-hook ones also take ``preserve_message`` when called:
    ``@hooks.pre_turn(preserve_message=True)``.
    """

    def __init__(self, registry: HookRegistry, package: str) -> None:
        """Bind the facade to a registry and a package name.

        Args:
            registry: The central registry to register into.
            package: Name every registration is tagged with.
        """
        self._registry = registry
        self._package = package

    @overload
    def pre_turn(self, fn: PreTurnHook, /) -> PreTurnHook: ...

    @overload
    def pre_turn(
        self, /, *, preserve_message: bool | None = None, other_people: bool = False
    ) -> Callable[[PreTurnHook], PreTurnHook]: ...

    def pre_turn(
        self,
        fn: PreTurnHook | None = None,
        /,
        *,
        preserve_message: bool | None = None,
        other_people: bool = False,
    ) -> PreTurnHook | Callable[[PreTurnHook], PreTurnHook]:
        """Register a ``pre_turn`` hook under this package.

        Args:
            fn: The hook callable, when used bare as ``@hooks.pre_turn``.
            preserve_message: Save its output into the transcript (default
                False: recomputed every turn, never saved).
            other_people: Run it in chats with other people, and only there,
                instead of in the owner's own. What it returns, they may read.

        Returns:
            ``fn`` unchanged, or a decorator that registers and returns it.
        """

        def register(hook: PreTurnHook) -> PreTurnHook:
            self._registry.register_pre_turn(
                self._package,
                hook,
                preserve_message=preserve_message,
                other_people=other_people,
            )
            return hook

        return register if fn is None else register(fn)

    @overload
    def session_start(self, fn: SessionStartHook, /) -> SessionStartHook: ...

    @overload
    def session_start(
        self, /, *, preserve_message: bool | None = None
    ) -> Callable[[SessionStartHook], SessionStartHook]: ...

    def session_start(
        self,
        fn: SessionStartHook | None = None,
        /,
        *,
        preserve_message: bool | None = None,
    ) -> SessionStartHook | Callable[[SessionStartHook], SessionStartHook]:
        """Register a ``session_start`` hook under this package.

        Args:
            fn: The hook callable, when used bare as ``@hooks.session_start``.
            preserve_message: Save its output into the transcript (default
                True: a real message that persists across turns).

        Returns:
            ``fn`` unchanged, or a decorator that registers and returns it.
        """

        def register(hook: SessionStartHook) -> SessionStartHook:
            self._registry.register_session_start(
                self._package, hook, preserve_message=preserve_message
            )
            return hook

        return register if fn is None else register(fn)

    def post_turn(self, fn: PostTurnHook) -> PostTurnHook:
        """Register a ``post_turn`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_post_turn(self._package, fn)
        return fn

    def post_tool(self, fn: PostToolHook) -> PostToolHook:
        """Register a ``post_tool`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_post_tool(self._package, fn)
        return fn

    def pre_tool(self, fn: PreToolHook) -> PreToolHook:
        """Register a ``pre_tool`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_pre_tool(self._package, fn)
        return fn

    def covers(self, fn: CoversHook) -> CoversHook:
        """Register a ``covers`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_covers(self._package, fn)
        return fn

    def keeps_cards(self, fn: KeepsCardsHook) -> KeepsCardsHook:
        """Register a ``keeps_cards`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_keeps_cards(self._package, fn)
        return fn

    def session_made(self, fn: SessionMadeHook) -> SessionMadeHook:
        """Register a ``session_made`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_session_made(self._package, fn)
        return fn

    def chat_card(self, fn: ChatCardHook) -> ChatCardHook:
        """Register a ``chat_card`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_chat_card(self._package, fn)
        return fn

    def chat_ready(self, fn: ChatReadyHook) -> ChatReadyHook:
        """Register a ``chat_ready`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_chat_ready(self._package, fn)
        return fn

    def chat_tools(self, fn: ChatToolsHook) -> ChatToolsHook:
        """Register a ``chat_tools`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_chat_tools(self._package, fn)
        return fn

    def scope(self, fn: ScopeHook) -> ScopeHook:
        """Register this package's ``scope`` hook.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_scope(self._package, fn)
        return fn

    def tool_list(
        self, name: str, allow: tuple[str, ...], deny: tuple[str, ...] = ()
    ) -> None:
        """Register a permission group: a list of tools a chat may be given.

        Args:
            name: The group's name; a built-in or configured group of it wins.
            allow: Tool names, globs or ``server:<name>`` entries it offers.
            deny: The ones it leaves out of ``allow``.
        """
        self._registry.tool_lists[name] = ToolProfile(allow=allow, deny=deny)

    def command(self, name: str) -> Callable[[CommandHook], CommandHook]:
        """Register an owner slash command under this package.

        Args:
            name: Command name, without the leading slash.

        Returns:
            A decorator that registers its function and returns it unchanged.
        """

        def register(fn: CommandHook) -> CommandHook:
            self._registry.register_command(self._package, name, fn)
            return fn

        return register
