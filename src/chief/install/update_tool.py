"""The native ``update`` tool: switch to the newest release and restart into it."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from chief.install.update import sync_deps, update
from chief.provider.base import ToolSpec
from chief.restart.notice import RestartNotice
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

_UPDATE_SPEC = ToolSpec(
    name="update",
    description=(
        "Update core to the newest release tag from update.source and restart "
        "into it; a release that fails its boot health check reverts itself. "
        "Takes minutes."
    ),
    parameters={"type": "object", "properties": {}},
)


def _configured_source() -> str:
    """Read ``update.source`` from the live config, checked as a start would."""
    return check_startable().update_source


def register_update_tool(
    registry: ToolRegistry,
    *,
    repo_dir: Path,
    request: Callable[[RestartNotice | None], str],
    outside_turn: Callable[[], AbstractContextManager[None]],
    load_source: Callable[[], str] = _configured_source,
    sync: Callable[[Path], str | None] = sync_deps,
) -> None:
    """Register the ``update`` tool.

    Args:
        registry: The tool registry to add it to.
        repo_dir: The box's git checkout.
        request: Asks for the deferred restart, reporting back per the notice;
            returns what it waits for, or empty when it is due.
        outside_turn: Keeps a restart that can wait from cutting the update.
        load_source: Reads the release source; may raise on a bad config.
        sync: Installs the dependencies; returns an error message or ``None``.
    """

    async def run(context: ToolContext | None = None) -> str:
        try:
            source = await asyncio.to_thread(load_source)
        except Exception as exc:
            return (
                "error: config.yaml is invalid; not updated.\n"
                f"{type(exc).__name__}: {exc}"
            )
        said: list[str] = []
        switched: list[str] = []
        with outside_turn():
            await asyncio.to_thread(
                update,
                repo_dir=repo_dir,
                source=source,
                say=said.append,
                sync=sync,
                on_switched=switched.append,
            )
        if switched:
            reason = f"update to {switched[0]}"
            waits = request(
                RestartNotice(context.channel, context.thread_key, reason)
                if context
                else None
            )
            if waits:
                said.append(
                    f"restarting into it {waits}\nTell the owner what it waits for."
                )
            else:
                said.append("restarting into it after this turn")
        return "\n".join(said)

    registry.register(Tool(_UPDATE_SPEC, run, wants_context=True))
