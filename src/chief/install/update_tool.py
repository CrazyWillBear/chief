"""The native ``update`` tool: newest release and packages, run outside the sandbox."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from chief.config import Config
from chief.install.update import sync_deps
from chief.install.update_box import update_box
from chief.provider.base import ToolSpec
from chief.restart.notice import RestartNotice
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

_UPDATE_SPEC = ToolSpec(
    name="update",
    description=(
        "Update core to the newest release tag from update.source and restart "
        "into it; a release that fails its boot health check reverts itself. "
        "Also fetch the newest packages from packages_repo and list what each "
        "changed installed one needs. Takes minutes."
    ),
    parameters={
        "type": "object",
        "properties": {
            "packages_only": {
                "type": "boolean",
                "description": "only fetch packages: core stays, nothing restarts",
            }
        },
    },
)


def register_update_tool(
    registry: ToolRegistry,
    *,
    repo_dir: Path,
    request: Callable[[RestartNotice | None], str],
    outside_turn: Callable[[], AbstractContextManager[None]],
    load: Callable[[], Config] = check_startable,
    sync: Callable[[Path], str | None] = sync_deps,
) -> None:
    """Register the ``update`` tool.

    Args:
        registry: The tool registry to add it to.
        repo_dir: The box's git checkout.
        request: Asks for the deferred restart, reporting back per the notice;
            returns what it waits for, or empty when it is due.
        outside_turn: Keeps a restart that can wait from cutting the update.
        load: Reads the live config; may raise on a bad one.
        sync: Installs the dependencies; returns an error message or ``None``.
    """

    async def run(
        context: ToolContext | None = None, packages_only: bool = False
    ) -> str:
        try:
            config = await asyncio.to_thread(load)
        except Exception as exc:
            return (
                "error: config.yaml is invalid; not updated.\n"
                f"{type(exc).__name__}: {exc}"
            )
        said: list[str] = []
        switched: list[str] = []
        with outside_turn():
            await asyncio.to_thread(
                update_box,
                repo_dir=repo_dir,
                config=config,
                say=said.append,
                sync=sync,
                on_switched=switched.append,
                packages_only=packages_only is True,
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
