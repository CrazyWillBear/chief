"""Applying config.yaml's MCP servers, gate lists and settings while chief runs.

The ``reload`` tool and ``/reload`` take the same path. The file is read once, the owner
is asked with a card of exactly what would change, new servers connect beside the old
ones, and everything changes in one step between turns. Whatever goes wrong before that
step changes nothing.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from chief.adapters.base import OWNER, Message
from chief.agent.mcp_hide import tool_list
from chief.approvals import Answer, Approval, Card
from chief.audit import AuditLog
from chief.card_frame import CallQuestion
from chief.card_surface import CardSurface
from chief.commands import CommandHandler
from chief.config import Config
from chief.gate_policy import GatePolicy
from chief.gate_store import load_approved
from chief.gate_text import NO, YES, numbered_answers
from chief.handover import DESKTOP_CLOSED, desktop_closed
from chief.mcpclient.config import ServerConfig, tool_prefix
from chief.mcpclient.manager import CLOSE_SECONDS, Connection, McpManager
from chief.missing_models import MissingModels
from chief.provider.base import ToolSpec
from chief.reload.plan import (
    Plan,
    ReloadRefused,
    Running,
    compare,
    read_twice,
    unsaid,
)
from chief.reload.settings import SETTINGS
from chief.restart.controller import RestartController
from chief.restart.quiet import NotQuietError, between_turns
from chief.startcheck import check_startable
from chief.tools import Tool, ToolContext, ToolRegistry

logger = logging.getLogger(__name__)

_BUSY = "a reload is already under way; its result comes as a message"
_SPEC = ToolSpec(
    name="reload",
    description=(
        "Apply config.yaml's mcp_servers, gate lists, typesafe.screen_tools and "
        "screen_threshold, budget, quiet_hours, compaction, squads, peers, "
        "subagents.idle_timeout_s, shell.timeout_seconds and output_limit, "
        "stream.channel_defaults, update.schedule, models, classifiers, the "
        "provider_* keys, the typesafe settings and both model keys (in secrets/) "
        "without a restart, after changing them; also tries failed MCP servers "
        "again. The owner is asked with a card of what changes. It applies after "
        "this turn and the result comes as a message. Other keys need `restart`, "
        "and are named."
    ),
    parameters={"type": "object", "properties": {}},
)

#: Says something to the chat that asked: (where, text, whether to wake it).
Tell = Callable[[ToolContext, str, bool], Awaitable[None]]


@dataclass
class Reloader:
    """Holds what chief runs on, and applies what config.yaml says instead.

    Attributes:
        path: config.yaml.
        config: The applied config; a reload moves it forward.
        servers: Each configured server's parsed config, a failed one's too.
        manager: Runs the servers.
        registry: Told why a desktop server's tools are not there.
        policy: The gate's lists.
        approved_file: Where "always" answers were saved once; still read.
        screened: The tool globs the injection screen reads live.
        apply_settings: Sets the changed settings, waiting for nothing.
        reschedule: Replaces the update schedule after its key changed.
        cards: Shows the card.
        restart: Counts the turns; a restart or update goes first.
        tell: Says the result.
        live: Puts into the applied config what chief itself changed since, given
            the new one.
        learned: Puts into a read config what chief learned that no file says.
        missing: Knows each chat's stored model, and tells the owner of a missing
            one.
        needs_walls: Says whether a server's entry needs a restart to be walled off.
        audit: Records each card's answer and each change.
        warn: Tells the owner of names a new server no longer reads from the instance.
    """

    path: Path
    config: Config
    servers: dict[str, ServerConfig]
    manager: McpManager
    registry: ToolRegistry
    policy: GatePolicy
    approved_file: Path
    screened: list[str]
    apply_settings: Callable[[Config, set[str]], None]
    reschedule: Callable[[Config], Awaitable[None]]
    cards: CardSurface
    restart: RestartController
    tell: Tell
    live: Callable[[Config, Config], Config]
    learned: Callable[[Config], Config]
    missing: MissingModels
    needs_walls: Callable[[Mapping[str, Any]], bool]
    audit: AuditLog
    warn: Callable[[Iterable[ServerConfig]], Awaitable[None]]

    def __post_init__(self) -> None:
        """Start with no reload under way."""
        self._busy = False
        # Old connections that are still ending.
        self._ending: list[asyncio.Task[None]] = []

    async def request(self, context: ToolContext, *, wake: bool) -> str:
        """Read config.yaml and start applying it; the rest is told later.

        Args:
            context: The chat that asked.
            wake: Whether the result starts a turn there, or is only posted.

        Returns:
            What to say now.
        """
        if self._busy:
            return _BUSY
        self._busy = True
        started = False
        try:
            plan = await self._plan()
            if not (plan.changes or plan.retry or plan.closed):
                nothing = "Nothing to reload: what it applies is as written."
                return "\n".join([nothing, *_restart_note(plan)])
            task = asyncio.create_task(self._run(plan, context, wake))
            self.cards.approvals.follow(task)
            started = True
        except ReloadRefused as refused:
            return f"error: {refused}. Nothing changed."
        except Exception as error:
            return f"error: {unsaid(error)}. Nothing changed."
        finally:
            self._busy = started
        if plan.changes:
            return "a card asks the owner about the changes; the result comes later"
        return "trying again what failed; the result comes as a message"

    async def _plan(self) -> Plan:
        if not self.manager.booted:  # boot would undo what is swapped in
            raise ReloadRefused("chief is still connecting its MCP servers")
        data, new = await asyncio.to_thread(read_twice, self.path, check_startable)
        running = Running(
            config=self.live(self.config, new),
            servers=self.servers,
            failed=list(self.manager.failed),
            approved=self.policy.approved,
            tools=self.manager.tools,
            needs_walls=self.needs_walls,
            chats=await self.missing.stored(),
            learned=self.learned,
        )
        approved = set(new.gate_approved) | load_approved(self.approved_file)
        return compare(running, data, new, approved, desktop_closed())

    async def _run(self, plan: Plan, context: ToolContext, wake: bool) -> None:
        """Ask, apply and report; holds the one place a reload has until done."""
        card: Card | None = None
        said = ""
        try:
            while True:
                if plan.changes:
                    card, verdict = await self._ask(plan, context)
                    if verdict is not Approval.ONCE:
                        if verdict is not None:
                            no = verdict is Approval.DENY
                            why = "the owner said no" if no else "the card expired"
                            said = f"not done: {why}."
                        return
                    if await asyncio.to_thread(self.path.read_bytes) != plan.data:
                        await self.cards.approvals.finish(card.id)
                        again = "config.yaml changed since the card"
                        await self._say(context, f"{again}; reading it anew.", False)
                        plan = await self._plan()
                        continue
                said = await self._apply(plan)
                return
        except (ReloadRefused, NotQuietError) as refused:
            said = f"nothing changed: {refused}."
        except Exception as error:
            said = f"it failed: {unsaid(error)}"
        finally:
            self._busy = False  # before it is said: the next may be asked at once
            if said:
                await self._say(context, said, wake)
            if card is not None:
                await self.cards.approvals.finish(card.id)

    async def _ask(
        self, plan: Plan, context: ToolContext
    ) -> tuple[Card, Approval | None]:
        """Show the card and wait; None for the verdict if it was taken back."""
        note = "\n".join(_restart_note(plan))
        listed = "\n".join(plan.changes)

        def question(card_id: int) -> str:
            text = f"reload config.yaml? (#{card_id}) It would:\n{listed}\n"
            text += f"{note}\n" if note else ""
            return CallQuestion(
                f"{text}{numbered_answers(card_id, (YES, NO))}",
                tool=_SPEC.name,
                title="Reload the config?",
                args={"changes": listed},
                note=note,
            )

        approvals = self.cards.approvals
        card = await approvals.park(
            context.thread_key, question, self.cards.sender(context), call=_SPEC.name
        )
        resolution = await card.future
        approvals.taken(card.id)
        if isinstance(resolution, Answer):
            # "always" has nothing to save here; it is this one yes.
            said = resolution.verdict
            verdict = Approval.DENY if said is Approval.DENY else Approval.ONCE
            await approvals.keep(card.id, verdict)
            self.cards.closed(card, verdict.value)
            self.audit.record("reload", outcome=verdict.value, changes=plan.changes)
            return card, verdict
        self.cards.closed(card, resolution.value)
        self.audit.record("reload", outcome=resolution.value, changes=plan.changes)
        return card, Approval.DENY if resolution.value == "expired" else None

    async def _apply(self, plan: Plan) -> str:
        """Connect the new servers, then change everything between two turns."""
        prepared: list[Connection] = []
        failed: list[str] = []
        if self._ending:  # one may still refresh the login of a server back again
            _, pending = await asyncio.wait(self._ending, timeout=CLOSE_SECONDS)
            self._ending = [*pending]
            if pending and any(c.auth == "oauth" for c in plan.servers.values()):
                raise ReloadRefused("an old connection is still closing; try again")
        try:
            for name, config in {**plan.servers, **plan.retry}.items():
                if self.restart.leaving():
                    raise NotQuietError("chief is restarting, updating or stopping")
                # Again: a file it runs may have been written since the card.
                if self.needs_walls(plan.new.mcp_servers[name]):
                    why = (
                        f"mcp_servers.{name} only starts with a restart: the shell "
                        "can change what it would run"
                    )
                    if name in plan.servers:
                        raise ReloadRefused(why)
                    failed.append(why)
                    continue
                try:
                    prepared.append(await self.manager.prepare(config))
                except Exception as error:
                    why = f"mcp_servers.{name} did not start: {unsaid(error)}"
                    if name in plan.servers:  # all of what was approved, or nothing
                        raise ReloadRefused(why) from error
                    self.manager.failed[name] = str(error)
                    failed.append(why)
            if not (prepared or plan.changes or plan.closed):
                nothing = "nothing left to apply: config.yaml matches what runs."
                return "\n".join([*failed, *_restart_note(plan)]) or nothing
            said = await between_turns(
                self.restart,
                partial(self._swap, plan, prepared, failed),
                self.cards.approvals.handing_over,
            )
            if "update_schedule" in plan.settings:
                said += await self._reschedule(plan.new)
            # What a chat names can go missing with either.
            if {"provider_aliases", "model_profiles", "profile_notices"} & set(
                plan.settings
            ):
                await self.missing.tell_owner()
            await self.warn([server.config for server in prepared if server.shown])
            return said
        finally:
            for server in prepared:
                if not server.shown:
                    await self.manager.discard(server)

    async def _reschedule(self, new: Config) -> str:
        """Put the new update schedule in the database; say so if that fails."""
        try:
            await self.reschedule(new)
        except Exception as error:  # the rest is applied: don't say it all failed
            return f"\nupdate.schedule was not applied, reload again: {unsaid(error)}"
        # Only now, so that a failed one is asked for again.
        self.config = replace(self.config, update_schedule=new.update_schedule)
        return ""

    def _swap(self, plan: Plan, prepared: list[Connection], failed: list[str]) -> str:
        """Change everything at once; nothing here waits."""
        up = [server for server in prepared if server.up]
        for server in prepared:
            name = server.config.name
            if not server.up and name in plan.servers:
                raise ReloadRefused(f"mcp server {name!r} dropped before it was put in")
            if not server.up:
                failed.append(f"mcp server {name} dropped as it came back")
        changed = {s.config.name for s in up if s.config.name in self.servers}
        leaving = {*plan.removed, *(s.config.name for s in up)}
        gone = {tool for name in leaving for tool in self.manager.tools(name)}
        gone |= set(plan.new.gate_never) - self.policy.never
        withdrawn = self.cards.approvals.withdraw_where(partial(_asks_about, gone))
        self._ending += self.manager.swap(up, plan.removed)
        # Removed yet still configured: it needs the desktop, which is closed.
        desktop = [n for n in plan.removed if n in plan.new.mcp_servers]
        for name in (*plan.closed, *desktop):
            self.registry.turn_off(tool_prefix(name), DESKTOP_CLOSED)
        self._set_gate(plan)
        self.apply_settings(plan.new, plan.settings)
        self._remember(plan, up)
        lines = ["Reloaded config.yaml."]
        lines += [f'removed "{name}"' for name in plan.removed]
        for server in up:
            name = server.config.name
            known = "changed" if name in changed else "added"
            verb = "up again:" if name in plan.retry else known
            tools = self.manager.tools(name)
            if tools:
                lines.append(f"{verb} {tool_list(name, tools)}")
            elif server.config.auth == "oauth":
                lines.append(f"{verb} {name}: it needs a sign-in, /login {name}")
            else:
                lines.append(f"{verb} {name}: it has no tools")
            if skipped := self.manager.skipped(name):
                taken = ", ".join(skipped)
                lines.append(f"  not registered, another server has: {taken}")
        lines += [f"needs chief's desktop, which is closed: {n}" for n in plan.closed]
        lines += failed
        if withdrawn:
            lines.append(f"{withdrawn} waiting card(s) withdrawn; their chats are told")
        self.audit.record("reload", outcome="applied", changes=plan.changes)
        return "\n".join([*lines, *_restart_note(plan)])

    def _set_gate(self, plan: Plan) -> None:
        new = plan.new
        self.policy.never = frozenset(new.gate_never)
        # Only the differences, in place: an "always" tapped since the card stays.
        self.policy.approved.difference_update(plan.before - plan.approved)
        self.policy.approved.update(plan.approved - plan.before)
        always_ask = frozenset(new.gate_always_ask)
        self.policy.rules = replace(self.policy.rules, always_ask=always_ask)
        self.policy.always_scope = new.gate_always_scope
        self.screened[:] = new.typesafe_screen_tools

    def _remember(self, plan: Plan, up: list[Connection]) -> None:
        """Keep what was applied, so the next reload compares against it."""
        for name in plan.removed:
            self.servers.pop(name, None)
        self.servers.update({server.config.name: server.config for server in up})
        entries = dict(plan.new.mcp_servers)
        for name in plan.held:
            if (old := self.config.mcp_servers.get(name)) is None:
                del entries[name]
            else:
                entries[name] = old
        new = plan.new
        self.config = replace(
            self.config,
            mcp_servers=entries,
            gate_never=new.gate_never,
            gate_approved=new.gate_approved,
            gate_always_ask=new.gate_always_ask,
            gate_always_scope=new.gate_always_scope,
            typesafe_screen_tools=new.typesafe_screen_tools,
            # The update schedule's is kept once its row is written.
            **{
                name: getattr(new, name)
                for name in SETTINGS
                if name != "update_schedule"
            },
        )

    async def _say(self, context: ToolContext, text: str, wake: bool) -> None:
        try:
            await self.tell(context, f"[chief] Reload: {text}", wake)
        except Exception:
            logger.exception("could not report a reload to %s", context.thread_key)


def _asks_about(tools: set[str], card: Card) -> bool:
    question = card.question
    return isinstance(question, CallQuestion) and question.parts["tool"] in tools


def _restart_note(plan: Plan) -> list[str]:
    if not plan.restart:
        return []
    return [f"Not applied, needs a restart: {', '.join(plan.restart)}"]


def register_reload_tool(registry: ToolRegistry, reloader: Reloader) -> None:
    """Register the ``reload`` tool.

    Args:
        registry: The tool registry to add it to.
        reloader: Does the reload.
    """

    async def reload(context: ToolContext | None = None) -> str:
        if context is None:
            return "error: reload needs a session context"
        return await reloader.request(context, wake=True)

    registry.register(Tool(_SPEC, reload, wants_context=True))


def reload_command(reloader: Reloader) -> CommandHandler:
    """Build ``/reload``: the tool's own path, asked by the owner.

    Args:
        reloader: Does the reload.

    Returns:
        The command handler.
    """

    async def handle(args: str, message: Message) -> str:
        if message.sender != OWNER:
            return "error: only the owner can reload the config."
        context = ToolContext(message.thread_key, message.channel)
        return await reloader.request(context, wake=False)

    return handle
