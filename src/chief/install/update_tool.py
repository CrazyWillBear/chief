"""The native ``update`` tool: newest release and packages, run outside the sandbox."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

from chief.config import Config
from chief.install.update import sync_deps, update
from chief.install.update_box import update_box
from chief.provider.base import ToolSpec
from chief.restart.controller import RestartController
from chief.restart.notice import RestartNotice
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

logger = logging.getLogger(__name__)

_UPDATE_SPEC = ToolSpec(
    name="update",
    description=(
        "Update core to the newest release tag from update.source and restart "
        "into it; a release that fails its boot health check reverts itself. "
        "Also fetch the newest packages from packages_repo and list what each "
        "changed installed one needs. Takes minutes. A newer core release first "
        "waits a limited time for running subagents, and none starts meanwhile: the "
        "answer then says what it waits for, and the outcome comes to this chat."
    ),
    parameters={
        "type": "object",
        "properties": {
            "packages_only": {
                "type": "boolean",
                "description": "only fetch packages: core stays, nothing restarts",
            },
            "now": {
                "type": "boolean",
                "description": "don't wait for subagents, or end a wait under way; "
                "only when the owner asks for it",
            },
        },
    },
)


def register_update_tool(
    registry: ToolRegistry,
    *,
    repo_dir: Path,
    restart: RestartController,
    tell: Callable[[ToolContext, str, bool], Awaitable[None]],
    load: Callable[[], Config] = check_startable,
    sync: Callable[[Path], str | None] = sync_deps,
) -> None:
    """Register the ``update`` tool.

    Args:
        registry: The tool registry to add it to.
        repo_dir: The box's git checkout.
        restart: Has an update wait for running subagents, and restarts into it.
        tell: Brings the asking chat the outcome of an update that waited; False
            leaves it there for the next boot instead of waking the chat now.
        load: Reads the live config; may raise on a bad one.
        sync: Installs the dependencies; returns an error message or ``None``.
    """

    async def read_config() -> Config | str:
        """Read the config, or say why chief could not start from it."""
        try:
            return await asyncio.to_thread(load)
        except Exception as exc:
            return (
                "error: config.yaml is invalid; not updated.\n"
                f"{type(exc).__name__}: {exc}"
            )

    async def install(config: Config, context: ToolContext | None) -> tuple[bool, str]:
        """Update now; say whether core moved, then what happened."""
        said: list[str] = []
        switched: list[str] = []
        with restart.installing():
            await asyncio.to_thread(
                update_box,
                repo_dir=repo_dir,
                config=config,
                say=said.append,
                sync=sync,
                on_switched=switched.append,
            )
        if switched:
            reason = f"update to {switched[0]}"
            # The old code must not run on the new files: no second wait.
            restart.request(
                RestartNotice(context.channel, context.thread_key, reason)
                if context
                else None,
                now=True,
            )
        return bool(switched), "\n".join(said)

    async def install_later(context: ToolContext | None) -> bool:
        """Update at the end of a wait and tell the chat; say whether core moved."""
        switched = False
        try:
            config = await read_config()
            if isinstance(config, str):
                outcome = config
            else:
                switched, outcome = await install(config, context)
        except Exception as exc:
            logger.exception("an update that waited for subagents failed")
            outcome = f"error: the update failed: {type(exc).__name__}: {exc}"
        if switched:
            outcome += "\nChief restarts into it by itself: do not call `restart`."
        if context is not None:
            try:
                text = f"[chief] The update that waited is over:\n{outcome}"
                await tell(context, text, not switched)
            except Exception:
                logger.exception("could not report an update to %s", context.thread_key)
        return switched

    async def run(
        context: ToolContext | None = None,
        packages_only: bool = False,
        now: bool = False,
    ) -> str:
        config = await read_config()
        if isinstance(config, str):
            return config
        said: list[str] = []
        newer: list[str] = []
        with restart.outside_turn():
            if packages_only is not True:
                await asyncio.to_thread(
                    update,
                    repo_dir=repo_dir,
                    source=config.update_source,
                    say=said.append,
                    only_look=newer.append,
                )
            if not newer:
                await asyncio.to_thread(
                    update_box,
                    repo_dir=repo_dir,
                    config=config,
                    say=said.append,
                    packages_only=True,
                )
                return "\n".join(said)
        waits = restart.wait_to_update(partial(install_later, context), now=now is True)
        if waits:
            return (
                f"{newer[0]} is out; nothing has changed yet. It is installed {waits}\n"
                "No new subagents start until then. Chief then restarts by itself, and "
                "the chat that asked first hears how it went. Tell the owner what it "
                "waits for; they can have you update now."
            )
        switched, outcome = await install(config, context)
        return f"{outcome}\nrestarting into it after this turn" if switched else outcome

    registry.register(Tool(_UPDATE_SPEC, run, wants_context=True))
