"""Native tool for the agent to manage its own sessions (threads)."""

from typing import Any

from chief.agent.manager import SessionManager
from chief.agent.mcp_hide import approve_hide, parse_globs, unmatched_note
from chief.agent.seeding import create_seeded
from chief.agent.squad_link import DeleteRefusedError
from chief.gate import AskApproval
from chief.policy import RESULT_MODES, StreamPolicy, owner_audience
from chief.provider.base import ToolSpec
from chief.provider.model_names import UnknownModelError
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="session",
    description=(
        "Manage the threads (sessions) this daemon knows about. "
        "action=list takes nothing and reports every thread; `(owner)` marks "
        "a thread whose surface reaches only the owner, `(owner, primary)` "
        "the one to forward to the owner through. "
        "action=create needs `thread_key` (plus optional `channel`, defaulting "
        "to this thread's channel); it pre-registers the thread row so it shows "
        "up in list and the web cockpit. Optional overrides seed the thread: "
        "`policy` its live stream policy (deltas/tools booleans, results one "
        "of lazy|inline|off, send_guard), `model` its model (a configured alias "
        "or backend model id), `effort` its reasoning effort (e.g. "
        "low|medium|high; off sends none). model/effort only seed a NEW "
        "thread; on an existing one they error (use switch_model there). On an "
        "existing thread a `policy` updates its override (without one, create "
        "just reports the thread already exists). "
        "action=delete needs `thread_key` and removes the thread entirely. "
        "action=clear needs `thread_key` and wipes its transcript, keeping the "
        "row. delete/clear refuse your own thread and any thread mid-turn; "
        "delete refuses a squad's leader while the squad has members, and only "
        "a squad's leader may delete or clear its sessions. "
        "action=mcp sets which tools of `opt_in` MCP servers (hidden from "
        "every thread by default) a thread sees: `mcp` is a list of globs over "
        "full tool names (e.g. mcp_big_*), [] hides them again, omitted reports "
        "the current list; `thread_key` defaults to this thread. Applies from "
        "that thread's next model call. "
        "action=mcp_hide is its opt-out mirror: `mcp` globs over full MCP tool "
        "names (any server) that thread never sees, winning over action=mcp; "
        "same [] / omitted / `thread_key` rules. Changing the list asks the "
        "owner on an approval card first; reporting it does not. "
        "action=proxy sets which session speaks to the owner for a web chat: "
        "`proxy` is on (the owner's primary thread), off (the chat itself) or a "
        "thread_key; omitted reports it; `thread_key` defaults to this thread. "
        "A change asks the owner on an approval card first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list",
                    "create",
                    "delete",
                    "clear",
                    "mcp",
                    "mcp_hide",
                    "proxy",
                ],
            },
            "thread_key": {"type": "string"},
            "channel": {
                "type": "string",
                "description": "channel for create; defaults to this thread's",
            },
            "policy": {
                "type": "object",
                "description": "create-only: seed the thread's stream policy",
                "properties": {
                    "deltas": {"type": "boolean"},
                    "tools": {"type": "boolean"},
                    "results": {"type": "string", "enum": list(RESULT_MODES)},
                    "send_guard": {"type": "boolean"},
                },
            },
            "model": {
                "type": "string",
                "description": "create-only: alias or model id the thread runs on",
            },
            "effort": {
                "type": "string",
                "description": "create-only: reasoning effort, or off",
            },
            "mcp": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "mcp: globs of opt-in MCP tools to show; "
                    "mcp_hide: globs of MCP tools to hide"
                ),
            },
            "proxy": {
                "type": "string",
                "description": "proxy-only: on, off or a session's thread_key",
            },
        },
        "required": ["action"],
    },
)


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
    """

    def _tag(channel: str, thread: str) -> str:
        if (channel, thread) == primary:
            return " (owner, primary)"
        return " (owner)" if owner_audience(channel, thread, owner_handles) else ""

    async def _list() -> str:
        rows = await manager.list_sessions()
        if not rows:
            return "no sessions"
        return "\n".join(session_line(r, _tag(r["channel"], r["thread"])) for r in rows)

    async def _create(
        context: ToolContext,
        thread_key: str,
        channel: str | None,
        policy: dict[str, object] | None,
        model: str | None,
        effort: str | None,
    ) -> str:
        # Seed-only: changing an existing thread's model goes through that
        # thread's own approval-gated switch_model, never `session`'s gate.
        seeding = bool(model or effort)
        exists_error = (
            f"error: model/effort only seed a new thread; '{thread_key}' "
            "exists — change it with switch_model (or /effort) in that thread"
        )
        if seeding and await manager.channel(thread_key) is not None:
            return exists_error
        stream_policy = None
        if policy is not None:
            try:
                stream_policy = StreamPolicy.from_dict(policy).to_dict()
            except ValueError as exc:
                return f"error: invalid stream policy: {exc}"
        try:
            created = await create_seeded(
                manager,
                model_aliases,
                thread_key,
                channel or context.channel,
                model=model or None,
                effort=effort,
                stream_policy=stream_policy,
            )
        except UnknownModelError as exc:
            return f"error: {exc}"
        if seeding and not created:  # the row appeared after the check
            return exists_error
        if created:
            return f"session '{thread_key}' registered"
        if stream_policy:
            return f"session '{thread_key}' already exists — stream policy updated"
        return f"session '{thread_key}' already exists"

    async def _wipe_problem(context: ToolContext, thread_key: str) -> str | None:
        problem = await manager.squads.reach_problem(
            context.thread_key, thread_key, wipes=True
        )
        return f"error: {problem}" if problem else None

    async def _delete(context: ToolContext, thread_key: str) -> str:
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
        if not await manager.clear(thread_key):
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
        if not thread_key:
            return f"error: {action} needs thread_key"
        if action == "create":
            return await _create(context, thread_key, channel, policy, model, effort)
        if action == "delete":
            return await _delete(context, thread_key)
        return await _clear(context, thread_key)

    registry.register(Tool(_SPEC, session, wants_context=True))
