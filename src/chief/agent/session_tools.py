"""Native tool for the agent to manage its own sessions (threads)."""

from collections.abc import Awaitable, Callable, Mapping, Set
from functools import partial
from typing import Any

from chief.agent.manager import SessionManager
from chief.agent.mcp_globs import mcp_offered
from chief.agent.mcp_hide import (
    PLAIN_GLOBS,
    GlobAction,
    approve_glob_change,
    is_plain,
    parse_globs,
    show_note,
    unmatched_note,
)
from chief.agent.seeding import create_made, left_behind
from chief.agent.session_spec import SESSION_SPEC
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.tool_sets import REPORTING_TOOLS, ToolSets
from chief.agent.wipe import ShieldedError
from chief.audit import AuditLog
from chief.gate import AskApproval
from chief.hooks.pretool import SessionMadeHook
from chief.owner import deletable
from chief.persistence.chat_schedules import SchedulesChangedError
from chief.persistence.models import ScheduleRow
from chief.persistence.session_dirs import tidy_key
from chief.persistence.session_files import OWNER_HOLDER
from chief.policy import (
    DEFAULT_CHANNEL_DEFAULTS,
    INTERNAL_CHANNELS,
    StreamPolicy,
    is_address,
    owner_audience,
    partial_base,
)
from chief.provider.model_names import UnknownModelError
from chief.schedule_text import ended_note
from chief.tools import Tool, ToolContext, ToolRegistry, matches

# Told once per ``tools`` change: the session changed, who changed it, the note.
ToolsChangedHook = Callable[[str, str, str], Awaitable[None]]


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


def _new_channel(thread_key: str, maker_channel: str) -> str:
    """The channel of a new chat that names none: its maker's, or web.

    On an outside channel, a key that is nobody's address would count as a chat
    with other people.
    """
    if maker_channel in INTERNAL_CHANNELS or is_address(thread_key):
        return maker_channel
    return "web"


def _names(value: list[object] | None) -> list[str] | None:
    """The tool names in a list argument, or None when one is not a string."""
    if value is None:
        return []
    names = [item for item in value if isinstance(item, str)]
    return names if len(names) == len(value) else None


def register_session_tools(
    registry: ToolRegistry,
    manager: SessionManager,
    *,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    model_aliases: Set[str] = frozenset(),
    ask: AskApproval | None = None,
    on_made: SessionMadeHook | None = None,
    tool_sets: ToolSets,
    audit: AuditLog | None = None,
    on_tools_changed: ToolsChangedHook | None = None,
    channel_defaults: Mapping[str, StreamPolicy] = DEFAULT_CHANNEL_DEFAULTS,
) -> None:
    """Register the session tool (list/create/delete/clear/mcp/mcp_hide/tools/proxy).

    Args:
        registry: Registry to add the tool to.
        manager: Session manager the tool acts on.
        owner_handles: Handles whose threads are tagged ``(owner)`` in ``list``.
        primary: The ``(channel, thread)`` from ``owner.primary_target``, tagged
            ``(owner, primary)``: the one thread a forward to the owner goes to.
        model_aliases: Configured model aliases ``create``'s ``model`` accepts.
        ask: Approval-card path an MCP list or proxy change raises; without it,
            ``mcp``, ``mcp_hide`` and ``proxy`` can only report.
        on_made: Told each time ``create`` makes a new thread, with its maker.
        tool_sets: The per-session tool offers ``tools`` changes.
        audit: Where each ``tools`` change is recorded.
        on_tools_changed: Hears of each ``tools`` change; absent in unit wiring,
            so no note is sent.
        channel_defaults: The stream policy a partial ``policy`` fills from when
            the thread has no override.
    """

    def _tag(channel: str, thread: str) -> str:
        if (channel, thread) == primary:
            return " (owner, primary)"
        return " (owner)" if owner_audience(channel, thread, owner_handles) else ""

    async def _list(caller: str) -> str:
        rows = await manager.list_sessions()
        if not rows:
            return "no sessions"
        leaders = await manager.squads.leaders()
        led = set(leaders.values())
        if manager.squads.cut_off(caller):  # its siblings are not named to it
            mine = leaders.get(caller)
            rows = [
                r
                for r in rows
                if r["thread"] == caller or leaders.get(r["thread"]) != mine
            ]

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
        known = await manager.channel(thread_key)
        exists = known is not None
        channel = channel or known or _new_channel(thread_key, context.channel)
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
        # Replies go to the key, so it has to be someone imessage can text.
        if not exists and channel == "imessage" and not is_address(thread_key):
            return (
                f"error: '{thread_key}' is no address, so its imessage chat could "
                "text nobody; pass the number with country code, the email or the "
                "group's chat id, or use chat_setup, which takes a contact's name"
            )
        if (
            not exists
            and channel in INTERNAL_CHANNELS
            and not manager.owner_only(channel, thread_key)
        ):
            return (
                f"error: '{thread_key}' is someone's address, so its chat can't be on "
                f"the {channel} channel; give the `channel` they write on, such as "
                "imessage"
            )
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
            left = left_behind(
                manager,
                manager.files.limits_of(context.thread_key),
                guests=not manager.owner_only(context.channel, context.thread_key),
                owners=manager.owner_only(channel, thread_key),
            )
            created = await create_made(
                manager,
                model_aliases,
                thread_key,
                channel,
                context.thread_key,
                on_made,
                model=model or None,
                effort=effort,
                stream_policy=stream_policy,
            )
        except UnknownModelError as exc:
            return f"error: {exc}"
        except OSError as exc:
            return f"error: '{thread_key}' not made: {exc}"
        if seeding and not created:  # the row appeared after the check
            return exists_error
        if created:
            return f"session '{thread_key}' registered" + (
                f"; it is on the group full alone, without {', '.join(left)}"
                if left
                else ""
            )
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

    async def _delete(
        context: ToolContext, thread_key: str, keep_commands: bool
    ) -> str:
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
        ended: list[ScheduleRow] = []
        try:
            deleted = await manager.delete(
                thread_key,
                keep_commands=keep_commands,
                ended=ended,
                shown=context.schedules,
            )
        except SchedulesChangedError as refusal:
            return (
                f"error: '{thread_key}' not deleted: {refusal} on the owner's card; "
                "call delete again for a card with the ones it has now"
            )
        except DeleteRefusedError as refusal:
            return f"error: '{thread_key}' can't be deleted: {refusal}"
        except ShieldedError as refusal:
            return f"error: {refusal}"
        if not deleted:
            return busy_error(thread_key)
        note = ended_note(thread_key, ended)
        return f"session '{thread_key}' deleted" + (f"\n{note}" if note else "")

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

    def _newly_shown(
        target: str, globs: tuple[str, ...], other_people: bool
    ) -> dict[str, list[str]]:
        """The opt-in tools a new show list gives a session that hasn't them now.

        By server, each list and the servers in order.
        """
        mcp = manager.mcp
        offered = partial(
            mcp_offered,
            opt_in=mcp.opt_in,
            registered=mcp.registered,
            hidden=mcp.hidden(target),
            named=partial(tool_sets.names_tool, target, other_people=other_people),
        )
        found: dict[str, list[str]] = {}
        for name in sorted(mcp.opt_in):
            if (
                offered(name, shown=globs)
                and not offered(name, shown=mcp.shown(target))
                and tool_sets.admits(target, name, other_people=other_people)
            ):
                found.setdefault(tool_sets.server_of(name), []).append(name)
        return dict(sorted(found.items()))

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
        # Loads its stored globs; never remakes a chat deleted since the look above.
        if await manager.existing(target) is None:
            return f"error: no session '{target}'"
        state = manager.mcp
        action: GlobAction = "hide" if hide else "show"
        current = state.hidden(target) if hide else state.shown(target)
        if globs is not None and globs != current:  # else nothing to ask
            note = ""
            if not hide:
                if not all(map(is_plain, globs)):
                    return PLAIN_GLOBS
                other_people = not manager.owner_only(channel, target)
                newly = _newly_shown(target, globs, other_people)
                there = {*current, *state.registered, *state.opt_in}
                absent = [g for g in globs if "*" not in g and g not in there]
                note = show_note(newly, absent, globs, other_people)
            if not await approve_glob_change(ask, context, target, globs, action, note):
                # ``ApprovalBroker.ask`` DENY also covers an unanswered card.
                return f"{action} list not changed: it was not approved"
            still = await manager.channel(target) == channel
            now = state.hidden(target) if hide else state.shown(target)
            if now != current or not still:
                return f"error: '{target}' or its list changed meanwhile; ask again"
        if globs is not None:
            (state.set_hidden if hide else state.set_shown)(target, globs)
        current = state.hidden(target) if hide else state.shown(target)
        if hide:
            names, kind, label = state.registered, "MCP", "hidden"
        else:
            names, kind, label = state.opt_in, "opt-in", "opt-in"
        shown = f"session '{target}' {label} MCP tools: {', '.join(current) or 'none'}"
        left_out = [
            name
            for name in sorted(names)
            if not hide
            and matches(name, current)
            and not tool_sets.admits(
                target, name, other_people=not manager.owner_only(channel, target)
            )
        ]
        if left_out:
            shown += (
                f" (still not offered, as its groups or Off switches leave them out: "
                f"{', '.join(left_out)})"
            )
        return shown + unmatched_note(current, names, kind)

    async def _may_change(caller: str, target: str) -> bool:
        """Say whether ``caller`` may take or give back ``target``'s tools.

        A squad member's tools are its leader's to change; any other session's
        are its maker's, unless that maker is a squad member. Neither may do it
        from outside the target's squad.
        """
        leaders = await manager.squads.leaders()
        if await manager.squads.reach_problem(caller, target, wipes=target in leaders):
            return False
        if target in leaders:
            return leaders[target] == caller
        return caller not in leaders and await manager.made_by(target) == caller

    async def _tools(
        context: ToolContext,
        thread_key: str | None,
        take: list[object] | None,
        give_back: list[object] | None,
    ) -> str:
        if not thread_key:
            return "error: tools needs thread_key"
        if context.thread_key == OWNER_HOLDER:
            return "error: 'owner' is the owner's name; no session can act as it"
        if thread_key == context.thread_key:
            return "error: a session can't change its own tools"
        if await manager.channel(thread_key) is None:
            return f"error: no session '{thread_key}'"
        if not await _may_change(context.thread_key, thread_key):
            return (
                "error: only the leader of this session's squad, or the session "
                "that made it while it is in no squad, can change its tools"
            )
        if await manager.shielded(thread_key):
            return f"error: '{thread_key}' is guarded; only the owner can change it"
        taking, returning = _names(take), _names(give_back)
        if taking is None or returning is None:
            return "error: take and give_back are lists of tool names"
        if kept := [name for name in taking if name in REPORTING_TOOLS]:
            return f"error: {', '.join(kept)} can't be taken; it reports back"
        known = {spec.name for spec in registry.specs()}
        if unknown := [name for name in taking if name not in known]:
            return f"error: no tool named {', '.join(unknown)}"
        off = dict(tool_sets.off(thread_key))
        took: list[str] = []
        given: list[str] = []
        refused: list[str] = []
        for name in taking:
            holder = off.get(name)
            if holder is None:
                off[name] = context.thread_key
                took.append(name)
            elif holder != context.thread_key:
                refused.append(f"{name} is already taken by {holder}")
        maker = await manager.made_by(context.thread_key)
        others = not owner_audience(context.channel, context.thread_key, owner_handles)
        for name in returning:
            holder = off.get(name)
            if holder is None:
                continue
            # A holder that is gone, or can no longer change this, lost its hold.
            # Then the caller must itself be offered the tool, and must not hand
            # it back to the session that made the caller.
            lapsed = holder != OWNER_HOLDER and (
                await manager.channel(holder) is None
                or not await _may_change(holder, thread_key)
            )
            if holder == context.thread_key or (
                lapsed
                and tool_sets.admits(context.thread_key, name, other_people=others)
                and thread_key != maker
            ):
                del off[name]
                given.append(name)
            else:
                refused.append(f"{name} is not yours to give back")
        if not (took or given):
            if refused:
                return f"error: {'; '.join(refused)}"
            return f"session '{thread_key}' tools: no change"
        try:
            manager.files.set_tools_off(thread_key, off)
        except OSError as error:
            return f"error: {error}"
        if audit is not None:
            audit.record(
                "session_tools",
                by=context.thread_key,
                thread=thread_key,
                took=took,
                gave_back=given,
            )
        parts = []
        if took:
            parts.append(f"took {', '.join(took)}")
        if given:
            parts.append(f"gave back {', '.join(given)}")
        summary = "; ".join([*parts, *refused])
        if on_tools_changed is not None:
            # One note, from the session that changed the tools, to the one changed.
            await on_tools_changed(
                thread_key, context.thread_key, f"your tools changed: {summary}"
            )
        return f"session '{thread_key}' tools: {summary}"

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
        take: list[object] | None = None,
        give_back: list[object] | None = None,
        keep_commands: bool = False,
    ) -> str:
        if context is None:
            return "error: session needs a session context"
        if action == "list":
            return await _list(context.thread_key)
        # A cut-off member acts on itself and its leader alone. Refused before any
        # lookup, whose answer would show which sessions exist.
        if thread_key:
            if manager.squads.cut_off(context.thread_key):
                if problem := await manager.squads.reach_problem(
                    context.thread_key, thread_key
                ):
                    return f"error: {problem}"
        if action in ("mcp", "mcp_hide"):
            return await _mcp(context, thread_key, mcp, hide=action == "mcp_hide")
        if action == "tools":
            return await _tools(context, thread_key, take, give_back)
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
            return await _delete(context, thread_key, keep_commands is True)
        return await _clear(context, thread_key)

    registry.register(Tool(SESSION_SPEC, session, wants_context=True))
