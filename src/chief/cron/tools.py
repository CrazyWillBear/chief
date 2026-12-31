"""Native tool for the agent to manage its own schedules."""

import json
from typing import Any

from chief.agent.squad_link import NoSquads
from chief.approvals import Approval
from chief.card_frame import CallQuestion
from chief.cron.service import CronService
from chief.cron.timing import validate_spec
from chief.gate import AskApproval
from chief.gate_text import NO, YES, numbered_answers
from chief.persistence.models import ScheduleRow
from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry
from chief.wake_target import (
    COMMAND_TARGET_ERROR,
    FRESH_SELF_ERROR,
    NO_STORED_ERROR,
    Squads,
    closed_row,
    delete_reply,
    own_rows,
    retarget_reply,
    shielded_error,
    unknown_session,
)

_SPEC = ToolSpec(
    name="schedule",
    description=(
        "Manage recurring schedules. action=create needs `description`, "
        "`spec` (5-field cron like '0 9 * * *' or '@every <seconds>'), and "
        "exactly one of `prompt` (wakes this thread to do it, deferring out "
        "of quiet hours) or `command` (runs a shell command unattended — no "
        "model turn, no approval at fire time, so creating one asks the "
        "owner first and ignores quiet hours). All times are UTC — convert a "
        "local wall-clock time to UTC before building the cron spec. A "
        "`prompt` schedule takes an optional `target_session` (an existing "
        "session's thread_key; which session it wakes, default this thread). "
        "action=list takes nothing. action=delete needs `schedule_id`. "
        "action=retarget needs `schedule_id` and re-points a prompt "
        "schedule's wake to `target_session` (default this thread). "
        "A `prompt` schedule may set `fresh`=true to wipe its target session's "
        "transcript before every fire (a clean slate each run); fresh needs an "
        "explicit `target_session` other than this thread, and not a guarded one. "
        "Aiming at another session asks the owner first if other people are in "
        "either chat, or in the one a retargeted schedule wakes now."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "delete", "retarget"],
            },
            "description": {"type": "string"},
            "spec": {"type": "string"},
            "prompt": {
                "type": "string",
                "description": "what to do each time it fires",
            },
            "command": {
                "type": "string",
                "description": (
                    "a shell command to run unattended instead of waking the "
                    "thread; creating one always asks the owner first"
                ),
            },
            "target_session": {
                "type": "string",
                "description": (
                    "thread_key of an existing session a prompt schedule "
                    "wakes; defaults to this thread. Not valid with `command`."
                ),
            },
            "schedule_id": {"type": "integer"},
            "fresh": {
                "type": "boolean",
                "description": (
                    "prompt schedules only: clear the target session's "
                    "transcript before each fire"
                ),
            },
        },
        "required": ["action"],
    },
)


def _row_line(row: ScheduleRow) -> str:
    target = f"runs `{row.command}`" if row.command else f"wakes {row.wake_thread}"
    if row.fresh and not row.command:
        target += " (fresh)"
    return f"#{row.id} [{row.spec}] {row.description} -> {target}"


async def _approve_command(
    ask: AskApproval | None, context: ToolContext, spec: str, command: str
) -> bool:
    """Ask the owner to approve a command schedule."""
    # A command runs with nobody present, so creation is the only control
    # point; no asker wired means refuse, rather than let a missing control
    # read as permission.
    if ask is None:
        return False

    # json.dumps escapes newlines, so neither field can draw its own
    # answer line and bury the real payload above or below it. This card
    # is the only control point for unattended shell execution — it must not
    # be forgeable by anything it is asking about.
    def question(card_id: int) -> str:
        warning = "it will run unattended, with no approval when it fires"
        return CallQuestion(
            f"approve a scheduled command on {json.dumps(spec)} (#{card_id})? "
            f"{warning}:\n{json.dumps(command)}\n"
            f"{numbered_answers(card_id, (YES, NO))}",
            tool="schedule",
            title="Schedule this command?",
            args={"when": spec, "command": command},
            note=f"{warning[0].upper()}{warning[1:]}.",
        )

    # ALWAYS has nothing to persist here — treat it as this one yes.
    return await ask(context, question, "schedule a command") is not Approval.DENY


async def _create(
    service: CronService,
    squads: Squads,
    ask: AskApproval | None,
    context: ToolContext | None,
    description: str | None,
    spec: str | None,
    prompt: str | None,
    command: str | None,
    target_session: str | None,
    fresh: bool = False,
) -> str:
    """Validate, approve when needed, and persist one schedule."""
    if context is None:
        return "error: create needs a session context"
    if not (description and spec) or bool(prompt) == bool(command):
        return (
            "error: create needs description, spec, and exactly one of "
            "prompt or command"
        )
    if command and target_session:
        return COMMAND_TARGET_ERROR
    if fresh and command:
        return "error: fresh applies to prompt schedules only"
    try:
        validate_spec(spec)
    except ValueError as exc:
        # Reject before the card: an unparsable spec would otherwise both
        # forge the card and wedge the schedule loop once persisted.
        return f"error: {exc}"
    if command and not await _approve_command(ask, context, spec, command):
        # Not "the owner declined" — DENY also covers an unanswered card
        # and an unparseable answer (see ``ApprovalBroker.ask`` DENY).
        return "schedule not created: the command was not approved"
    # Before the lookup, whose answer would show which sessions exist.
    target = target_session or context.thread_key
    if problem := await squads().reach_problem(context.thread_key, target, wipes=fresh):
        return f"error: {problem}"
    resolved = await service.store.resolve_wake_target(
        target_session, context.channel, context.thread_key
    )
    if resolved is None:
        return unknown_session(target_session)
    wake_channel, wake_thread = resolved
    if fresh and wake_thread == context.thread_key:
        return FRESH_SELF_ERROR
    if fresh and await service.store.shielded(wake_thread):
        return shielded_error(wake_thread)
    schedule_id = await service.create(
        description=description,
        spec=spec,
        wake_channel=wake_channel,
        wake_thread=wake_thread,
        prompt=prompt or "",
        command=command,
        fresh=fresh,
    )
    return f"schedule #{schedule_id} created"


def register_cron_tools(
    registry: ToolRegistry,
    service: CronService,
    ask: AskApproval | None = None,
    squads: Squads = NoSquads,
) -> None:
    """Register the schedule tool (create/list/delete/retarget).

    Args:
        registry: The tool registry to add it to.
        service: The cron service the tool acts through.
        ask: The approval-card path; without it, command schedules cannot be
            created at all.
        squads: The squad rules on who may wake whom.
    """

    async def schedule(
        action: str,
        context: ToolContext | None = None,
        description: str | None = None,
        spec: str | None = None,
        prompt: str | None = None,
        command: str | None = None,
        schedule_id: Any = None,
        target_session: str | None = None,
        fresh: bool = False,
        stored: dict[str, Any] | None = None,
    ) -> str:
        if stored is not None and action != "retarget":
            return NO_STORED_ERROR
        if action == "create":
            create_args = (description, spec, prompt, command, target_session)
            return await _create(
                service, squads, ask, context, *create_args, fresh is True
            )
        if action in ("retarget", "delete"):
            rows = await service.list_enabled()
            if closed := closed_row("schedule", rows, schedule_id, context, squads):
                return closed
        if action == "retarget":
            return await retarget_reply(
                "schedule",
                context,
                schedule_id,
                target_session,
                service.retarget,
                squads,
                wipes=await service.is_fresh(schedule_id),
                stored=stored,
            )
        if action == "list":
            rows = own_rows(await service.list_enabled(), context, squads)
            return "\n".join(_row_line(r) for r in rows) if rows else "no schedules"
        if action == "delete":
            return await delete_reply("schedule", schedule_id, service.delete)
        return f"error: unknown action '{action}'"

    registry.register(Tool(_SPEC, schedule, wants_context=True))
