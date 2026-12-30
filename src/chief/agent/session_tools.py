"""Native tool for the agent to manage its own sessions (threads)."""

from collections.abc import Mapping
from typing import Any

from chief.agent.manager import SessionManager
from chief.agent.mcp_hide import approve_hide, parse_globs, unmatched_note
from chief.agent.seeding import create_seeded
from chief.agent.session_spec import SESSION_SPEC
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.wipe import ShieldedError
from chief.gate import AskApproval
from chief.owner import deletable
from chief.persistence.session_files import tidy_key
from chief.policy import (
    DEFAULT_CHANNEL_DEFAULTS,
    StreamPolicy,
    owner_audience,
    partial_base,
)
from chief.provider.model_names import UnknownModelError
from chief.tools import Tool, ToolContext, ToolRegistry


def busy_error(thread_key: str) -> str:
    """Refusal string when a delete/clear targets a thread mid-turn."""
    return f"error: session '{thread_key}' is mid-turn; try again once idle"


def session_line(row: dict[str, Any], tag: str = "") -> str:
    """One session as ``[channel] thread{tag} — N msgs, last …``.

    Args:
        row: A row from :meth:`SessionManager.list_sessions`.
        tag: A note after the thread, such as who it belongs to.
    """
    return (
        f"[{row['channel']}] {row['thread']}{tag}"
        f" — {row['count']} msgs, last {row['last']}"
    )


def register_session_tools(
    registry: ToolRegistry,
    manager: SessionManager,
    *,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    model_aliases: frozenset[str] = frozenset(),
    ask: AskApproval | None = None,
    channel_defaults: Mapping[str, StreamPolicy] = DEFAULT_CHANNEL_DEFAULTS,
) -> None:
    """Register the session tool (list/create/delete/clear/mcp/mcp_hide/proxy).

    Args:
        registry: Registry to add the tool to.
        manager: Session manager the tool acts on.
        owner_handles: Handles whose threads are tagged ``(owner)`` in ``list``.
        primary: The ``(channel, thread)`` from ``owner.primary_target``, tagged
            ``(owner, primary)``: the one thread a forward to the owner goes to.
        model_aliases: Configured model aliases ``create``'s ``model`` accepts.
        ask: Approval-card path a hide-list or proxy change raises; without it,
            ``mcp_hide`` and ``proxy`` can only report.
        channel_defaults: The stream policy a partial ``policy`` fills from when
            the thread has no override.
    """

    def _tag(channel: str, thread: str) -> str:
        if (channel, thread) == primary:
            return " (owner, primary)"
        return " (owner)" if owner_audience(channel, thread, owner_handles) else ""

    async def _list() -> str:
        rows = await manager.list_sessions()
        if not rows:
            return "no sessions"
        leaders = await manager.squads.leaders()
        led = set(leaders.values())

        def squad(thread: str) -> str:
            if thread in leaders:
                return f" (in a squad led by {leaders[thread]})"
            return " (leads a squad)" if thread in led else ""

        return "\n".join(
            session_line(r, _tag(r["channel"], r["thread"]) + squad(r["thread"]))
            for r in rows
        )

    async def _create(
        context: ToolContext,
        thread_key: str,
        channel: str | None,
        policy: dict[str, object] | None,
        model: str | None,
        effort: str | None,
    ) -> str:
        if await manager.channel(thread_key) is None:
            thread_key = tidy_key(thread_key)
        exists = await manager.channel(thread_key) is not None
        channel = channel or context.channel
        # Seed-only: changing an existing thread's model goes through that
        # thread's own approval-gated switch_model, never `session`'s gate.
        seeding = bool(model or effort)
        exists_error = (
            f"error: model/effort only seed a new thread; '{thread_key}' "
            "exists — change it with switch_model (or /effort) in that thread"
        )
        if seeding and exists:
            return exists_error
        if not exists and (
            problem := manager.squads.new_key_problem(thread_key, channel)
        ):
            return f"error: {problem}"
        stream_policy = None
        if policy is not None:
            try:
                base = partial_base(
                    channel, await manager.stream_policy(thread_key), channel_defaults
                )
                stream_policy = StreamPolicy.from_dict(policy, base).to_dict()
            except ValueError as exc:
                return f"error: invalid stream policy: {exc}"
        try:
            created = await create_seeded(
                manager,
                model_aliases,
                thread_key,
                channel,
                model=model or None,
                effort=effort,
                stream_policy=stream_policy,
            )
        except UnknownModelError as exc:
            return f"error: {exc}"
        if seeding and not created:  # the row appeared after the check
            return exists_error
        if created:
            await manager.set_made_by(thread_key, context.thread_key)
            return f"session '{thread_key}' registered"
        if stream_policy:
            if await manager.stream_policy(thread_key) != stream_policy:
                return f"error: '{thread_key}' exists; its stream policy was not saved"
            return f"session '{thread_key}' already exists — stream policy updated"
        return f"session '{thread_key}' already exists"

    async def _wipe_problem(context: ToolContext, thread_key: str) -> str | None:
        problem = await manager.squads.reach_problem(
            context.thread_key, thread_key, wipes=True
        )
        return f"error: {problem}" if problem else None

    async def _delete(context: ToolContext, thread_key: str) -> str:
        # These send the caller to someone who may delete it; nobody may delete Main.
        if deletable(thread_key):
            if thread_key == context.thread_key:
                return (
                    "error: the thread you are mid-turn in can't self-delete — it "
                    "races the in-flight transcript commit; the owner must remove "
                    "it (or clear it with the /clear command)."
                )
            if problem := await _wipe_problem(context, thread_key):
                return problem
        try:
            deleted = await manager.delete(thread_key)
        except DeleteRefusedError as refusal:
            return f"error: '{thread_key}' can't be deleted: {refusal}"
        except ShieldedError as refusal:
            return f"error: {refusal}"
        if not deleted:
            return busy_error(thread_key)
        return f"session '{thread_key}' deleted"

    async def _clear(context: ToolContext, thread_key: str) -> str:
        if thread_key == context.thread_key:
            return (
                "error: refusing to clear the thread you are mid-turn in — it "
                "races the in-flight transcript commit. Use the /clear owner "
                "command, which runs before the turn."
            )
        if problem := await _wipe_problem(context, thread_key):
            return problem
        try:
            cleared = await manager.clear(thread_key, actor="agent")
        except ShieldedError as refusal:
            return f"error: {refusal}"
        if not cleared:
            return busy_error(thread_key)
        return f"session '{thread_key}' cleared"

    async def _mcp(
        context: ToolContext, thread_key: str | None, mcp: object, hide: bool
    ) -> str:
        target = thread_key or context.thread_key
        channel = await manager.channel(target)
        if channel is None:
            return f"error: no session '{target}'"
        globs = parse_globs(mcp)
        if isinstance(globs, str):
            return globs
        await manager.get_or_create(target, channel)  # loads its stored globs
        state = manager.mcp
        if hide:
            # A no-op (same list, or clearing an empty one) needs no card.
            if globs is not None and globs != state.hidden(target):
                if not await approve_hide(ask, context, target, globs):
                    # ``ApprovalBroker.ask`` DENY also covers an unanswered card.
                    return "hide list not changed: it was not approved"
                state.set_hidden(target, globs)
            current = state.hidden(target)
            names, kind, label = state.registered, "MCP", "hidden"
        else:
            if globs is not None:
                state.set_shown(target, globs)
            current = state.shown(target)
            names, kind, label = state.opt_in, "opt-in", "opt-in"
        shown = f"session '{target}' {label} MCP tools: {', '.join(current) or 'none'}"
        return shown + unmatched_note(current, names, kind)

    async def session(
        action: str,
        context: ToolContext | None = None,
        thread_key: str | None = None,
        channel: str | None = None,
        policy: dict[str, object] | None = None,
        model: str | None = None,
        effort: str | None = None,
        mcp: list[object] | None = None,
        proxy: str = "",
    ) -> str:
        if context is None:
            return "error: session needs a session context"
        if action == "list":
            return await _list()
        if action in ("mcp", "mcp_hide"):
            return await _mcp(context, thread_key, mcp, hide=action == "mcp_hide")
        if action == "proxy":
            target = thread_key or context.thread_key
            try:
                return await manager.squads.ask_proxy(ask, context, target, proxy)
            except ValueError as error:
                return f"error: {error}"
        if action not in ("create", "delete", "clear"):
            return f"error: unknown action '{action}'"
        if not (thread_key and thread_key.strip()):
            return f"error: {action} needs thread_key"
        if action == "create":
            return await _create(context, thread_key, channel, policy, model, effort)
        if action == "delete":
            return await _delete(context, thread_key)
        return await _clear(context, thread_key)

    registry.register(Tool(SESSION_SPEC, session, wants_context=True))
