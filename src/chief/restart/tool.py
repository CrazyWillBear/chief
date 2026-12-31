"""The native ``restart`` tool: reboot the daemon so instance changes load."""

import asyncio
from collections.abc import Callable

from chief.audit import AuditLog
from chief.provider.base import ToolSpec
from chief.restart.notice import RestartNotice
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

_RESTART_SPEC = ToolSpec(
    name="restart",
    description=(
        "Restart the daemon so config, MCP server and package hook changes load. "
        "Skills go live without one. "
        "Fires after your turn ends. Commits nothing and runs no checks; "
        "refused if chief couldn't start from config.yaml. `reason` is posted "
        "when you're back."
    ),
    parameters={"type": "object", "properties": {"reason": {"type": "string"}}},
)


async def _config_error(validate: Callable[[], object]) -> str | None:
    """Load the live config off the event loop; describe why it fails, if it does."""
    # Any load exception must refuse the restart: nothing rolls a boot back, so
    # a bad config.yaml value would crash-loop under the service manager.
    try:
        await asyncio.to_thread(validate)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def register_restart_tool(
    registry: ToolRegistry,
    request: Callable[[RestartNotice | None], None],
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

    async def restart(reason: str = "", context: ToolContext | None = None) -> str:
        if error := await _config_error(validate_config):
            return (
                "error: config.yaml is invalid; not restarted (it would "
                f"crash-loop the boot).\n{error}"
            )
        audit.record("restart", outcome="restarting", reason=reason)
        # The calling thread is recorded so the rebooted daemon reports back
        # where the restart was asked for.
        request(
            RestartNotice(context.channel, context.thread_key, reason)
            if context
            else None
        )
        return "restarting after this turn; no commit, no checks"

    registry.register(Tool(_RESTART_SPEC, restart, wants_context=True))
