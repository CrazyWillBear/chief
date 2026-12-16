"""The scope hook seam: let a package say what an "always" rule is for.

A tool listed in ``gate.always_scope`` with ``{hook: <package>}`` is scoped by
a value only that package can read, such as the site a browser page is on. Its
``scope`` hook gets the :class:`ToolCall` and the session's
:class:`ToolContext` and answers a string, or None when it can't tell. The gate
asks when it looks for a saved rule and again before a carded call runs.

A hook that raises, times out, or answers anything but a non-empty string
counts as None, which matches no rule and saves none.

This is not the ``pre_tool`` seam: it decides nothing.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from chief.provider.base import ToolCall
from chief.tools import ToolContext

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry

ScopeHook = Callable[[ToolCall, ToolContext], Awaitable[str | None]]
# What the gate calls: (package, call, context) -> the value, or None.
ScopeReader = Callable[[str, ToolCall, ToolContext], Awaitable[str | None]]


def scope_reader(
    hooks: "HookRegistry | None", timeout: float, logger: logging.Logger
) -> ScopeReader | None:
    """Build the scope callable the gate takes.

    Args:
        hooks: Registry to read scope hooks from, or None.
        timeout: Seconds a hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The reading callable, or None when there is no registry.
    """
    if hooks is None:
        return None

    async def read(package: str, call: ToolCall, context: ToolContext) -> str | None:
        hook = hooks.scope(package)
        if hook is None:
            return None
        try:
            value = await asyncio.wait_for(hook(call, context), timeout)
        except Exception:
            logger.error("scope hook %r failed", package, exc_info=True)
            return None
        if value is not None and not isinstance(value, str):
            logger.error("scope hook %r returned %r", package, value)
            return None
        return value or None

    return read
