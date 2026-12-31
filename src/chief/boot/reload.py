"""Boot phase for ``reload``: what it compares against and how it answers."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from chief.boot.walls import needs_walls
from chief.boot.wiring import Core, Gate
from chief.commands import CommandSet
from chief.config import Config
from chief.daemon import Peers
from chief.gate_store import APPROVED_NAME
from chief.mcpclient.config import ServerConfig
from chief.mcpclient.manager import McpManager
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.reload.reloader import Reloader, register_reload_tool, reload_command
from chief.tools import ToolContext

__all__ = ["build_reload"]


def build_reload(
    config: Config,
    core: Core,
    gate: Gate,
    peers: Peers,
    commands: CommandSet,
    manager: McpManager,
    servers: tuple[ServerConfig, ...],
    *,
    screened: list[str],
    apply_settings: Callable[[Config, set[str]], None],
    reschedule: Callable[[Config], Awaitable[None]],
    warn: Callable[[Iterable[ServerConfig]], Awaitable[None]],
    aliases: Mapping[str, Any],
    root: Path,
    read_only: tuple[Path, ...],
) -> None:
    """Register the ``reload`` tool and ``/reload``.

    Args:
        config: The config chief booted on.
        core: Core wiring whose live settings are compared against.
        gate: Its policy and cards' broker.
        peers: Wakes the chat that asked with the result.
        commands: Slash-command set that gets ``/reload``.
        manager: Runs the MCP servers.
        servers: The server configs chief booted with.
        screened: The tool globs the injection screen reads live.
        apply_settings: Sets changed settings (``boot/reload_settings.py``).
        reschedule: Replaces the update schedule.
        warn: Tells the owner of names a server no longer reads from the instance.
        aliases: The live alias table.
        root: The instance dir.
        read_only: What the shell can't change.
    """

    def live(running: Config, new: Config) -> Config:
        """``running`` with what chief has changed itself since it read it."""
        groups = running.tool_profiles
        if core.tool_sets.with_profiles(new.tool_profiles) == dict(
            core.tool_sets.lists
        ):
            groups = new.tool_profiles
        compactor = core.manager.compactor
        limit = None if compactor is None else compactor.default_limit
        # The classifiers ask what the Settings page last saved. ``downgrade`` is read
        # at boot alone, so one that save only read along is not running.
        asked = core.classifier.models
        models = {k: v for k, v in asked.roles.items() if k != "downgrade"}
        if "downgrade" in running.models:
            models["downgrade"] = running.models["downgrade"]
        return replace(
            running,
            models={**models, "default": core.manager.default_model},
            classifiers=dict(asked.own),
            compaction_limit=running.compaction_limit if limit is None else limit,
            compaction_idle_global_s=core.idle.global_s,
            default_effort=core.manager.defaults.effort,
            provider_aliases=dict(aliases),
            tool_profiles=groups,
        )

    async def tell(context: ToolContext, text: str, wake: bool) -> None:
        if not wake:
            await core.dispatcher.keep_notice(context.channel, context.thread_key, text)
            return
        message = PeerMessage(new_id(), CHIEF, context.thread_key, text)
        await peers.router.deliver(message, context.channel, text, wake=True)

    reloader = Reloader(
        path=root / "config.yaml",
        config=config,
        servers={server.name: server for server in servers},
        manager=manager,
        registry=core.registry,
        policy=gate.policy,
        approved_file=config.db_path.parent / APPROVED_NAME,
        screened=screened,
        apply_settings=apply_settings,
        reschedule=reschedule,
        warn=warn,
        cards=core.cards,
        restart=core.restart,
        tell=tell,
        live=live,
        needs_walls=partial(needs_walls, config=config, root=root, read_only=read_only),
        audit=gate.audit,
    )
    register_reload_tool(core.registry, reloader)
    commands.register("reload", reload_command(reloader))
