"""The native ``restart`` tool: reboot the daemon so instance changes load."""

import asyncio
from collections.abc import Callable
from typing import Protocol

from chief.audit import AuditLog
from chief.provider.base import ToolSpec
from chief.restart.notice import RestartNotice
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

_RESTART_SPEC = ToolSpec(
    name="restart",
    description=(
        "Restart the daemon so config and package hook changes load. Skills go live "
        "without one, and MCP servers and gate lists with `reload`. "
        "Fires after your turn ends. It waits a limited time for running "
        "subagents, and none starts meanwhile. `now` only when the owner asks to "
        "restart right away; it also ends a wait under way. Commits nothing and "
        "runs no checks; refused if chief couldn't start from config.yaml. "
        "`reason` is posted when you're back."
    ),
    parameters={
        "type": "object",
        "properties": {"reason": {"type": "string"}, "now": {"type": "boolean"}},
    },
)


class RequestRestart(Protocol):
    """Asks for the deferred restart, reporting back per the notice."""

    def __call__(
        self, notice: RestartNotice | None = None, *, now: bool = False
    ) -> str:
        """Ask for the restart; ``now`` ends any wait for subagents.

        Returns:
            Empty once the restart is due, else what it waits for.
        """
        ...


async def config_error(validate: Callable[[], object]) -> str | None:
    """Check that chief can start from its live config; say why not, if it can't.

    Args:
        validate: Loads the config as a start would; raises if it fails.

    Returns:
        The error as ``Type: message``, or None when chief can start.
    """
    # Any load exception must refuse the restart: nothing rolls a boot back, so
    # a bad config.yaml value would crash-loop under the service manager.
    try:
        await asyncio.to_thread(validate)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def register_restart_tool(
    registry: ToolRegistry,
    request: RequestRestart,
    audit: AuditLog,
    validate_config: Callable[[], object] = check_startable,
) -> None:
    """Register the ``restart`` tool.

    Args:
        registry: The tool registry to add it to.
        request: Asks for the deferred restart, reporting back per the notice.
        audit: Where each restart is recorded.
        validate_config: Checks the live config would let chief start; raises if not.
    """

    async def restart(
        reason: str = "", now: bool = False, context: ToolContext | None = None
    ) -> str:
        if error := await config_error(validate_config):
            return (
                "error: config.yaml is invalid; not restarted (it would "
                f"crash-loop the boot).\n{error}"
            )
        audit.record("restart", outcome="restarting", reason=reason)
        # The calling thread is recorded so the rebooted daemon reports back
        # where the restart was asked for.
        waits = request(
            RestartNotice(context.channel, context.thread_key, reason)
            if context
            else None,
            now=now,
        )
        if waits:
            return (
                f"restart waiting: it goes ahead {waits}\nNo new subagents start "
                "until then. Tell the owner what it waits for; they can have you "
                "restart now."
            )
        return "restarting after this turn; no commit, no checks"

    registry.register(Tool(_RESTART_SPEC, restart, wants_context=True))
