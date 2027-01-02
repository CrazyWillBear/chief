"""Boot phase for ``reload``: what it compares against and how it answers."""

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from functools import partial
from pathlib import Path

from chief.boot.walls import needs_walls
from chief.boot.wiring import Core, Gate
from chief.commands import CommandSet
from chief.config import Config
from chief.daemon import Peers
from chief.gate_store import APPROVED_NAME
from chief.mcpclient.config import ServerConfig
from chief.mcpclient.manager import McpManager
from chief.missing_models import MissingModels
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.provider.base import Provider
from chief.provider.sampling import SamplingPolicy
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
    provider: Provider,
    missing: MissingModels,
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
        provider: What the turns run on; its policy holds what it learned.
        missing: Knows each chat's stored model.
        root: The instance dir.
        read_only: What the shell can't change.
    """
    # A test's own provider learns nothing.
    policy = provider if isinstance(provider, SamplingPolicy) else None

    def laid_over(read: Config, *, saved: bool) -> Config:
        if policy is None:
            return read
        aliases = policy.learned(read.provider_aliases, saved=saved)
        return replace(read, provider_aliases=aliases)

    def live(running: Config, new: Config) -> Config:
        """``running`` with what chief has changed itself since it read it."""
        groups = running.tool_profiles
        if core.tool_sets.with_profiles(new.tool_profiles) == dict(
            core.tool_sets.lists
        ):
            groups = new.tool_profiles
        compactor = core.manager.compactor
        limit = None if compactor is None else compactor.default_limit
        # The classifiers ask what the Settings page last saved, and it saves these
        # two roles alone. Any other it read along is still to be applied.
        asked = core.classifier.models
        models = {**running.models, "default": core.manager.default_model}
        for role in ("classifier", "classifier_backup"):
            models.pop(role, None)
            if role in asked.roles:
                models[role] = asked.roles[role]
        defaults = core.manager.defaults
        # A file with no profiles has the old keys, overlaid below.
        profiles = dict(defaults.profiles) if new.model_profiles else {}
        return replace(
            laid_over(running, saved=True),
            model_profiles=profiles,
            default_profile=defaults.default if profiles else "",
            models=models,
            classifiers=dict(asked.own),
            compaction_limit=running.compaction_limit if limit is None else limit,
            compaction_idle_global_s=core.idle.global_s,
            default_effort=defaults.effort,
            tool_profiles=groups,
        )

    async def tell(context: ToolContext, text: str, wake: bool) -> None:
        if not wake:
            # A chat deleted meanwhile hears nothing: a notice would remake it.
            if not await core.manager.removed(context.thread_key):
                await core.dispatcher.keep_notice(
                    context.channel, context.thread_key, text
                )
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
        learned=partial(laid_over, saved=False),
        missing=missing,
        needs_walls=partial(needs_walls, config=config, root=root, read_only=read_only),
        audit=gate.audit,
    )
    register_reload_tool(core.registry, reloader)
    commands.register("reload", reload_command(reloader))
