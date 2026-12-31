"""Boot phase for ``reload``'s plain settings: who holds each, and how it is set."""

from collections.abc import Awaitable, Callable
from dataclasses import replace

from chief.boot.squads import Squads
from chief.boot.wiring import Core, compaction_settings
from chief.chats.setup import ChatSetup
from chief.config import Config
from chief.cron.timing import parse_quiet_hours
from chief.cron.updates import replace_update_schedule
from chief.daemon import Peers
from chief.idle_commands import IdleCompactCommand
from chief.reload.settings import SETTINGS
from chief.tools.shell.service import ShellService


def build_apply_settings(
    config: Config,
    core: Core,
    peers: Peers,
    squads: Squads,
    chats: ChatSetup | None,
    idle: IdleCompactCommand,
    shell: ShellService,
) -> tuple[Callable[[Config, set[str]], None], Callable[[Config], Awaitable[None]]]:
    """Build what puts changed settings into the running parts.

    Args:
        config: The config chief booted on; whatever waits for a restart is read
            from it.
        core: Holds most of what is set.
        peers: The loop warning, the subagents and the leaders' wake limit.
        squads: The member limit and the quiet notices.
        chats: The other holder of the member limit, where there is one.
        idle: What ``/idle-compact on`` sets.
        shell: The shells' limits.

    Returns:
        One that sets the changed fields, waiting for nothing, and one that then
        replaces the update schedule's row.
    """

    def with_settings(new: Config) -> Config:
        return replace(config, **{name: getattr(new, name) for name in SETTINGS})

    def apply(new: Config, changed: set[str]) -> None:
        # Only what changed: a command may have set the rest since the card.
        now = with_settings(new)

        def touched(prefix: str) -> bool:
            return any(name.startswith(prefix) for name in changed)

        if touched("budget_"):
            core.budget.set_limits(now.budget_cap_usd, now.budget_warn_ratio)
        if "quiet_hours" in changed:
            core.cron.set_quiet(parse_quiet_hours(now.quiet_hours))
        compactor = core.manager.compactor
        if touched("compaction_") and compactor is not None:
            settings = compaction_settings(now)
            compactor.configure(settings.pop("resolver"), **settings)
        if "compaction_limit" in changed:
            core.manager.set_default_autocompact(now.compaction_limit)
        if "compaction_idle_global_s" in changed:
            core.idle.global_s = now.compaction_idle_global_s
        if "compaction_idle_default_s" in changed:
            idle.set_default(now.compaction_idle_default_s)
        if "squads_max_members" in changed:
            squads.adder.set_max_members(now.squads_max_members)
            if chats is not None:
                chats.set_max_members(now.squads_max_members)
        if "squads_max_concurrent" in changed:
            core.manager.set_member_cap(now.squads_max_concurrent)
        if "squads_max_subagents" in changed:
            peers.member_slots.resize(now.squads_max_subagents)
        if "squads_quiet_minutes" in changed:
            squads.quiet.set_quiet_seconds(now.squads_quiet_minutes * 60)
        if "squads_outside_wakes_per_hour" in changed:
            peers.router.wake_limit.set_per_hour(now.squads_outside_wakes_per_hour)
        if touched("peers_"):
            peers.counter.configure(now.peers_loop_warn_count, now.peers_loop_window_s)
        if "subagents_idle_timeout_s" in changed:
            peers.pool.idle_timeout = float(now.subagents_idle_timeout_s)
        if touched("shell_"):
            shell.set_limits(now.shell_timeout_seconds, now.shell_output_limit)
        if "stream_channel_defaults" in changed:
            # In place: the dispatcher, the session tool and the web hold this one.
            config.stream_channel_defaults.clear()
            config.stream_channel_defaults.update(now.stream_channel_defaults)
        if "typesafe_screen_threshold" in changed:
            core.screen.set_threshold(now.typesafe_screen_threshold)

    async def reschedule(new: Config) -> None:
        # Autonomy waits for a restart, but says whether a start makes the row.
        wanted = replace(with_settings(new), update_autonomy=new.update_autonomy)
        await replace_update_schedule(core.cron, wanted)

    return apply, reschedule
