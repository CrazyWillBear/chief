"""Native tool for the agent to manage its own sessions (threads)."""

import json

from chief.agent.manager import SessionManager
from chief.approvals import Approval
from chief.gate import AskApproval
from chief.policy import RESULT_MODES, StreamPolicy, owner_audience
from chief.provider.base import ToolSpec
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT
from chief.tools import Tool, ToolContext, ToolRegistry, matches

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
        "row. delete/clear refuse your own thread and any thread mid-turn. "
        "action=mcp sets which tools of `opt_in` MCP servers (hidden from "
        "every thread by default) a thread sees: `mcp` is a list of globs over "
        "full tool names (e.g. mcp_big_*), [] hides them again, omitted reports "
        "the current list; `thread_key` defaults to this thread. Applies from "
        "that thread's next model call. "
        "action=mcp_hide is its opt-out mirror: `mcp` globs over full MCP tool "
        "names (any server) that thread never sees, winning over action=mcp; "
        "same [] / omitted / `thread_key` rules. Changing the list asks the "
        "owner on an approval card first; reporting it does not."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "create", "delete", "clear", "mcp", "mcp_hide"],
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
        },
        "required": ["action"],
    },
)


_GLOBS_ERROR = "error: mcp must be a list of non-empty glob strings"


def _parse_globs(mcp: object) -> tuple[str, ...] | None | str:
    """The stripped globs, None when omitted, or the error text when malformed."""
    # A bare string would iterate into one-char globs, `*` among them.
    if mcp is None:
        return None
    if not (
        isinstance(mcp, list) and all(isinstance(g, str) and g.strip() for g in mcp)
    ):
        return _GLOBS_ERROR
    return tuple(g.strip() for g in mcp)


def _unmatched_note(globs: tuple[str, ...], names: set[str], kind: str) -> str:
    """A note naming globs that match none of ``names`` (empty when all do)."""
    # A note, not a refusal: the server may not have connected yet.
    unmatched = [g for g in globs if not any(matches(t, (g,)) for t in names)]
    if not unmatched:
        return ""
    return (
        f" (matches no {kind} tool: {', '.join(unmatched)} — globs are "
        "over full names like mcp_<server>_<tool>)"
    )


async def _approve_hide(
    ask: AskApproval | None, context: ToolContext, target: str, globs: tuple[str, ...]
) -> bool:
    """Ask the owner to approve a thread's new hide list."""
    # `session` itself is often always-allowed, so the gate alone would never
    # card this; no asker wired means refuse, not a silent yes.
    if ask is None:
        return False
    # json.dumps escapes newlines, so no glob can forge its own answer line.
    question = (
        f"approve hiding MCP tools in session {json.dumps(target)}? new hide "
        f"list: {json.dumps(list(globs))}\nyes / no"
    )
    # ALWAYS has nothing to persist here — treat it as this one yes.
    return await ask(context, question) is not Approval.DENY


def _busy_error(thread_key: str) -> str:
    """Refusal string when a delete/clear targets a thread mid-turn."""
    return f"error: session '{thread_key}' is mid-turn; try again once idle"


def register_session_tools(
    registry: ToolRegistry,
    manager: SessionManager,
    *,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    model_aliases: frozenset[str] = frozenset(),
    ask: AskApproval | None = None,
) -> None:
    """Register the session tool (list/create/delete/clear/mcp/mcp_hide).

    Args:
        registry: Registry to add the tool to.
        manager: Session manager the tool acts on.
        owner_handles: Handles whose threads are tagged ``(owner)`` in ``list``.
        primary: The ``(channel, thread)`` from ``owner.primary_target``, tagged
            ``(owner, primary)``: the one thread a forward to the owner goes to.
        model_aliases: Configured model aliases ``create``'s ``model`` accepts.
        ask: Approval-card path a hide-list change raises; without it,
            ``mcp_hide`` can only report.
    """

    def _tag(channel: str, thread: str) -> str:
        if (channel, thread) == primary:
            return " (owner, primary)"
        return " (owner)" if owner_audience(channel, thread, owner_handles) else ""

    async def _list() -> str:
        rows = await manager.list_sessions()
        if not rows:
            return "no sessions"
        return "\n".join(
            f"[{r['channel']}] {r['thread']}{_tag(r['channel'], r['thread'])}"
            f" — {r['count']} msgs, last {r['last']}"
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
        name = None
        if model:
            try:
                name = validate_model_name(
                    model, aliases=model_aliases, default_model=manager.default_model
                )
            except UnknownModelError as exc:
                return f"error: {exc}"
        requested = channel or context.channel
        created = await manager.create(
            thread_key, requested, stream_policy=stream_policy
        )
        if seeding and not created:  # the row appeared after the check
            return exists_error
        if name:
            await manager.set_model(thread_key, requested, name)
        if effort and effort != DEFAULT:
            await manager.set_effort(thread_key, requested, effort)
        if created:
            return f"session '{thread_key}' registered"
        if stream_policy:
            return f"session '{thread_key}' already exists — stream policy updated"
        return f"session '{thread_key}' already exists"

    async def _delete(context: ToolContext, thread_key: str) -> str:
        if thread_key == context.thread_key:
            return (
                "error: the thread you are mid-turn in can't self-delete — it "
                "races the in-flight transcript commit; the owner must remove "
                "it (or clear it with the /clear command)."
            )
        if not await manager.delete(thread_key):
            return _busy_error(thread_key)
        return f"session '{thread_key}' deleted"

    async def _clear(context: ToolContext, thread_key: str) -> str:
        if thread_key == context.thread_key:
            return (
                "error: refusing to clear the thread you are mid-turn in — it "
                "races the in-flight transcript commit. Use the /clear owner "
                "command, which runs before the turn."
            )
        if not await manager.clear(thread_key):
            return _busy_error(thread_key)
        return f"session '{thread_key}' cleared"

    async def _mcp(
        context: ToolContext, thread_key: str | None, mcp: object, hide: bool
    ) -> str:
        target = thread_key or context.thread_key
        channel = await manager.channel(target)
        if channel is None:
            return f"error: no session '{target}'"
        globs = _parse_globs(mcp)
        if isinstance(globs, str):
            return globs
        await manager.get_or_create(target, channel)  # loads its stored globs
        state = manager.mcp
        if hide:
            if globs is not None:
                if not await _approve_hide(ask, context, target, globs):
                    # DENY also covers an unanswered card (gate_text.card_denied).
                    return "hide list not changed: it was not approved"
                await state.set_hidden(target, globs)
            current = state.hidden(target)
            names, kind, label = state.registered, "MCP", "hidden"
        else:
            if globs is not None:
                await state.set_shown(target, globs)
            current = state.shown(target)
            names, kind, label = state.opt_in, "opt-in", "opt-in"
        shown = f"session '{target}' {label} MCP tools: {', '.join(current) or 'none'}"
        return shown + _unmatched_note(current, names, kind)

    async def session(
        action: str,
        context: ToolContext | None = None,
        thread_key: str | None = None,
        channel: str | None = None,
        policy: dict[str, object] | None = None,
        model: str | None = None,
        effort: str | None = None,
        mcp: list[object] | None = None,
    ) -> str:
        if context is None:
            return "error: session needs a session context"
        if action == "list":
            return await _list()
        if action in ("mcp", "mcp_hide"):
            return await _mcp(context, thread_key, mcp, hide=action == "mcp_hide")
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
