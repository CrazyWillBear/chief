"""PackageHookRegistrar: the per-package decorator facade over the HookRegistry."""

from collections.abc import Callable
from typing import overload

from chief.config.schema import ToolProfile
from chief.hooks.posttool import PostToolHook
from chief.hooks.pretool import CoversHook, KeepsCardsHook, PreToolHook, SessionMadeHook
from chief.hooks.registry import (
    CommandHook,
    HookRegistry,
    PostTurnHook,
    PreTurnHook,
    SessionStartHook,
)
from chief.hooks.scope import ScopeHook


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
        self, /, *, preserve_message: bool | None = None
    ) -> Callable[[PreTurnHook], PreTurnHook]: ...

    def pre_turn(
        self, fn: PreTurnHook | None = None, /, *, preserve_message: bool | None = None
    ) -> PreTurnHook | Callable[[PreTurnHook], PreTurnHook]:
        """Register a ``pre_turn`` hook under this package.

        Args:
            fn: The hook callable, when used bare as ``@hooks.pre_turn``.
            preserve_message: Save its output into the transcript (default
                False: recomputed every turn, never saved).

        Returns:
            ``fn`` unchanged, or a decorator that registers and returns it.
        """

        def register(hook: PreTurnHook) -> PreTurnHook:
            self._registry.register_pre_turn(
                self._package, hook, preserve_message=preserve_message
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
        """Register a tool list a chat may be given.

        Args:
            name: The list's name; a built-in or configured list of it wins.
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
