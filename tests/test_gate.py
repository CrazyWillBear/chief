"""The gate: list decisions, read-only auto-allow, cards, always-allow, audit."""

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from chief.adapters.base import Adapter
from chief.agent.manager import SessionManager
from chief.approval_tools import CardOutcomes
from chief.approvals import (
    Answer,
    Approval,
    ApprovalBroker,
    MemoryLedger,
    Settled,
)
from chief.audit import AuditLog
from chief.card_frame import CallQuestion
from chief.card_surface import CardSurface
from chief.config import AlwaysScope
from chief.dispatch import Dispatcher
from chief.gate import (
    AskApproval,
    GatedTools,
    LeadRule,
    Outright,
    OwnerCard,
    OwnerRule,
    OwnerSend,
    ParkApproval,
    Reveal,
    Settle,
)
from chief.gate_cards import Parked
from chief.gate_held import held_notice, held_text
from chief.gate_outcomes import (
    Outcome,
    pending_approved,
    pending_denied,
    pending_expired,
    pending_withdrawn,
    scope_changed,
)
from chief.gate_policy import CORE_APPROVED, Decision, GatePolicy
from chief.gate_rules import CoreRules
from chief.gate_store import load_approved, save_approved
from chief.gate_surface import approval_asker, approval_parker, channel_announcer
from chief.gate_text import (
    NO_INTERNET,
    NO_SCOPE_NOTE,
    ONCE_ONLY_NOTE,
    UNNAMED_COPY_NOTE,
    announce_text,
    card_denied,
    card_question,
    hook_denied,
    network_card_question,
    never_denied,
    pending_text,
)
from chief.hooks.posttool import PostTool
from chief.hooks.pretool import PreTool, Ruling, Turn, Verdict, run_pre_tool
from chief.hooks.registry import HookRegistry
from chief.hooks.scope import scope_reader
from chief.hub import ObserverHub
from chief.permissions import Internet
from chief.persistence.session_files import SessionFiles
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall, ToolSpec
from chief.restart.controller import RestartController
from chief.tools import NeedsNetwork, SentText, Tool, ToolContext, ToolRegistry
from chief.tools.shell.network import command_parts, names_app, part_key
from tests.fakes import FakeProvider

CONTEXT = ToolContext(thread_key="cli:t", channel="cli")
NO_TURN = Turn([], 0)


def make_policy() -> GatePolicy:
    return GatePolicy(never=frozenset({"rm_rf"}), approved={"echo"})


def test_policy_decides_never_approved_ask() -> None:
    policy = make_policy()
    assert policy.decide("rm_rf") is Decision.NEVER
    assert policy.decide("echo") is Decision.APPROVED
    assert policy.decide("anything_else") is Decision.ASK


def test_star_wildcard_approves_every_tool() -> None:
    policy = GatePolicy(never=frozenset({"rm_rf"}), approved={"*"})
    assert policy.decide("anything") is Decision.APPROVED
    assert policy.decide("write_file") is Decision.APPROVED
    # never still wins over the wildcard.
    assert policy.decide("rm_rf") is Decision.NEVER


def test_once_only_card_says_always_counts_once() -> None:
    call = ToolCall(id="1", name="gray", arguments={})
    assert card_question(call, 2, once_only=True) == (
        f"approve tool call gray({{}}) (#2)? yes 2 / no 2 ({ONCE_ONLY_NOTE})"
    )


def test_a_reply_card_names_the_chat_it_answers_in() -> None:
    call = ToolCall(id="1", name="reply", arguments={"text": "hi"})
    question = card_question(call, 2, once_only=True, to="+1999")
    assert question.startswith("approve tool call reply({'text': 'hi'}) to +1999 (#2)?")
    assert question.parts["to"] == "+1999"


def test_a_card_for_any_other_tool_has_no_chat_part() -> None:
    call = ToolCall(id="1", name="gray", arguments={"to": "a"})
    assert card_question(call, 2).parts == {
        "tool": "gray",
        "title": "Allow \u201cgray\u201d?",
        "args": [("to", "a")],
        "note": "",
        "always": True,
    }


def test_a_web_card_with_no_always_says_it_can_be_allowed_once_only() -> None:
    call = ToolCall(id="1", name="gray", arguments={})
    once = "This can only be allowed once at a time."
    assert card_question(call, 2, once_only=True).parts["note"] == once
    assert card_question(call, 2, no_scope=True).parts["note"] == once


def test_core_approved_tools_need_no_list_entry() -> None:
    # The two login tools only ever hand the owner a link or take back what the
    # owner pasted, a withdrawal only cancels chief's own request, and rollback
    # and update take no card; all are approved by core, not by config.
    assert CORE_APPROVED == {
        "server_login",
        "server_login_complete",
        "withdraw_approval",
        "rollback",
        "update",
        "reload",
    }
    policy = GatePolicy()
    for name in CORE_APPROVED:
        assert policy.decide(name) is Decision.APPROVED


def test_never_still_beats_core_approved() -> None:
    policy = GatePolicy(never=frozenset({"server_login"}))
    assert policy.decide("server_login") is Decision.NEVER
    assert policy.decide("server_login_complete") is Decision.APPROVED


async def _no_blocking_card(
    context: ToolContext, question: Callable[[int], str], call: str
) -> Approval:
    raise AssertionError("a parking gate never blocks on a card")


def make_gated(
    tmp_path: Path,
    answer: Approval | Settled,
    *,
    on_always: object = None,
    announced: list[str] | None = None,
    pre_tool: PreTool | None = None,
    post_tool: PostTool | None = None,
    settled: list[Outcome] | None = None,
    park: ParkApproval | None = None,
    ask: AskApproval | None = None,
    parks: bool = True,
    rules: CoreRules | None = None,
    approved: set[str] | None = None,
    owner_rule: OwnerRule | None = None,
    lead_rule: LeadRule | None = None,
    outright: Outright | None = None,
    here: SessionFiles | None = None,
    context: ToolContext = CONTEXT,
    always_scope: dict[str, AlwaysScope] | None = None,
    others: bool = False,
    owner_send: OwnerSend | None = None,
    reveal: Reveal | None = None,
) -> tuple[GatedTools, list[str]]:
    """A gate whose cards are answered with ``answer`` the moment they park."""
    registry = ToolRegistry()

    async def echo(text: str = "", **_: object) -> str:
        return f"ran:{text}"

    specs = [
        ToolSpec(name="echo", description=".", parameters={}),
        ToolSpec(name="rm_rf", description=".", parameters={}),
        ToolSpec(name="gray", description=".", parameters={}),
        ToolSpec(name="peek", description=".", parameters={}, read_only=True),
        ToolSpec(name="server_login", description=".", parameters={}),
        *(
            ToolSpec(name=name, description=".", parameters={})
            for name in (
                "shell",
                "write_file",
                "schedule",
                "squad",
                "send_msg",
                "reply",
                "mcp_exa_search",
                "vault_rotate",
            )
        ),
    ]
    for spec in specs:
        registry.register(Tool(spec=spec, handler=echo))
    questions: list[str] = []

    async def answer_at_once(
        context: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        questions.append(question(1))
        resolution = answer if isinstance(answer, Settled) else Answer(answer)
        outcome = await settle(1, resolution)
        if settled is not None:
            settled.append(outcome)
        return Parked(1, held=False)

    async def announce(context: ToolContext, text: str) -> None:
        assert announced is not None
        announced.append(text)

    gated = GatedTools(
        registry=registry,
        policy=GatePolicy(
            never=frozenset({"rm_rf"}),
            approved={"echo"} if approved is None else approved,
            rules=rules or CoreRules(),
            always_scope=always_scope or {},
        ),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=context,
        ask=ask or _no_blocking_card,
        park=(park or answer_at_once) if parks else None,
        on_always=on_always,  # type: ignore[arg-type]
        announce=announce if announced is not None else None,
        pre_tool=pre_tool,
        post_tool=post_tool,
        owner_rule=owner_rule,
        lead_rule=lead_rule,
        outright=outright,
        here=here,
        others=others,
        owner_send=owner_send,
        reveal=reveal,
    )
    return gated, questions


async def test_a_call_the_wipe_rule_names_is_carded_though_it_is_approved(
    tmp_path: Path,
) -> None:
    async def names_echo(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        return OwnerCard("test_wipe") if call.name == "echo" else None

    gated, questions = make_gated(tmp_path, Approval.ONCE, owner_rule=names_echo)
    result = await gated.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "x"})
    )
    assert len(questions) == 1
    assert result == pending_text(1)


async def test_a_call_the_wipe_rule_passes_is_not_carded_when_approved(
    tmp_path: Path,
) -> None:
    async def names_nothing(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        return None

    gated, questions = make_gated(tmp_path, Approval.ONCE, owner_rule=names_nothing)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x"}))
    assert questions == []


async def test_a_wipe_cards_multi_line_reason_shows_every_line(tmp_path: Path) -> None:
    reason = "limits lost\nBob's schedules end with it:\nevery 5m: check"

    async def wipes(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        return OwnerCard("test_wipe", reason)

    gated, questions = make_gated(tmp_path, Approval.ONCE, owner_rule=wipes)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x"}))
    question = questions[0]
    assert isinstance(question, CallQuestion)
    for line in reason.splitlines():
        assert line in question
        assert line in str(question.parts["note"])


@pytest.mark.parametrize("always_asked", [False, True])
async def test_an_approved_call_is_told_which_schedules_its_card_named(
    tmp_path: Path, always_asked: bool
) -> None:
    async def wipes(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        return OwnerCard("test_wipe", "ends #7", ("7",))

    async def told(context: ToolContext) -> str:
        return f"named {context.schedules}"

    questions: list[str] = []

    async def approve(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        questions.append(question(1))
        return Approval.ONCE

    registry = ToolRegistry()
    spec = ToolSpec(name="told", description=".", parameters={})
    registry.register(Tool(spec, told, wants_context=True))
    asked = frozenset({"told"}) if always_asked else frozenset()
    gated = GatedTools(
        registry=registry,
        policy=GatePolicy(rules=CoreRules(always_ask=asked)),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=CONTEXT,
        ask=approve,
        owner_rule=wipes,
    )
    reply = await gated.dispatch(ToolCall(id="1", name="told", arguments={}))
    assert reply == "named ('7',)"
    [question] = questions
    assert "ends #7" in question


async def test_a_card_its_lead_rule_names_counts_always_once(tmp_path: Path) -> None:
    seen: list[str] = []
    promoted: list[str] = []

    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        return "lead message" if call.name == "gray" else None

    gated, questions = make_gated(
        tmp_path,
        Approval.HERE,
        on_always=promoted.append,
        pre_tool=fixed_decider(Verdict.ASK, seen),
        lead_rule=judged_lead,
    )
    call = ToolCall(id="1", name="gray", arguments={})
    await gated.dispatch(call)
    await gated.dispatch(call)
    assert len(questions) == 2 and ONCE_ONLY_NOTE in questions[0]
    assert promoted == [] and len(seen) == 2


async def test_an_approved_call_runs_without_a_card_whatever_its_lead_rule(
    tmp_path: Path,
) -> None:
    seen: list[str] = []

    async def judged_lead(call: ToolCall, context: ToolContext) -> str | None:
        return "lead message"

    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved={"gray"},
        pre_tool=fixed_decider(Verdict.ASK, seen),
        lead_rule=judged_lead,
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == "ran:"
    assert questions == [] and seen == []


def _says(value: bool) -> Outright:
    async def outright(call: ToolCall, context: ToolContext) -> bool:
        return value

    return outright


async def _lead(call: ToolCall, context: ToolContext) -> str | None:
    return "lead message"


async def test_a_lead_call_outright_still_cards_when_the_hook_asks(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved=set(),
        pre_tool=fixed_decider(Verdict.ASK),
        lead_rule=_lead,
        outright=_says(True),
    )
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    assert len(questions) == 1 and ONCE_ONLY_NOTE in questions[0]


async def test_a_lead_call_outright_is_cleared_when_the_hook_is_silent(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved=set(),
        pre_tool=fixed_decider(None),
        lead_rule=_lead,
        outright=_says(True),
    )
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"
    assert questions == []


async def test_a_lead_call_is_carded_when_outright_says_no_and_the_hook_is_silent(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved=set(),
        pre_tool=fixed_decider(None),
        lead_rule=_lead,
        outright=_says(False),
    )
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    assert len(questions) == 1


async def test_a_call_outright_clears_before_the_hooks_when_it_is_no_lead(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved=set(),
        pre_tool=fixed_decider(Verdict.ASK, seen),
        outright=_says(True),
    )
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"
    assert questions == [] and seen == []


async def test_never_tool_is_denied_without_asking(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.ONCE)
    result = await gated.dispatch(ToolCall(id="1", name="rm_rf", arguments={}))
    assert result == (
        "error: tool 'rm_rf' is on the gate's never list. No approval card can "
        "lift that — only the owner can, by changing `gate.never` in "
        "config.yaml. Do not retry it, do not edit that config yourself to "
        "lift it, and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop this line of work and tell the "
        "owner what you needed it for."
    )
    assert questions == []


async def test_approved_tool_runs_without_asking(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "x"})
    )
    assert result == "ran:x"
    assert questions == []


async def test_core_approved_tool_runs_without_a_card(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(
        ToolCall(id="1", name="server_login", arguments={"text": "rh"})
    )
    assert result == "ran:rh"
    assert questions == []


async def test_read_only_tool_auto_approves(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(ToolCall(id="1", name="peek", arguments={}))
    assert result == "ran:"
    assert questions == []


async def test_gray_tool_asks_and_runs_on_yes(tmp_path: Path) -> None:
    settled: list[Outcome] = []
    gated, questions = make_gated(tmp_path, Approval.ONCE, settled=settled)
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == pending_text(1)
    assert questions == [NUMBERED_CARD]
    assert settled == [
        pending_approved(1, ToolCall(id="1", name="gray", arguments={}), "ran:")
    ]


async def test_carded_call_returns_exact_pending_text_and_does_not_run(
    tmp_path: Path,
) -> None:
    parked: list[Settle] = []

    async def hold(
        context: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        parked.append(settle)
        return Parked(3, held=False)

    ran: list[str] = []

    async def note_run(call: ToolCall, result: str) -> str:
        ran.append(result)
        return result

    gated, _ = make_gated(tmp_path, Approval.ONCE, park=hold, post_tool=note_run)
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == "waiting for owner approval (#3); you'll be told the result."
    assert len(parked) == 1
    assert ran == []


async def test_gray_tool_denied_on_no(tmp_path: Path) -> None:
    settled: list[Outcome] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, settled=settled)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert settled == [
        pending_denied(1, ToolCall(id="1", name="gray", arguments={}), "")
    ]


async def test_a_card_decline_stays_revisitable_but_a_never_list_hit_does_not(
    tmp_path: Path,
) -> None:
    """The two denials must leave different doors open. A declined card is a
    decision the owner can reverse, so an absolute "never retry" would strand
    the model after the owner says go ahead. A never-list entry can only be
    changed by editing config — which `self-edit/SKILL.md` teaches as routine
    — so that route has to be named and forbidden, or the denial is advisory.
    """
    settled: list[Outcome] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, settled=settled)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    listed = await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    carded = settled[0].text

    assert "if they then tell you to go ahead" in carded
    assert "config" not in carded  # nothing for the model to go edit
    assert "do not edit that config yourself" in listed
    assert "go ahead" not in listed


async def test_card_denial_names_the_owner_not_the_never_list(
    tmp_path: Path,
) -> None:
    """The two denials must read differently: a card decline is a decision the
    owner can revisit, a never-list hit is not, and an agent told the wrong one
    either nags about a permanent denial or gives up on a retryable ask."""
    settled: list[Outcome] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, settled=settled)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    listed = await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    carded = settled[0].text
    assert "owner" in carded and "never list" not in carded
    assert "never list" in listed and "denied by the owner" not in listed
    # Both must carry the stop instruction; that is the whole point.
    for message in (carded, listed):
        assert "Do not retry" in message or "do not retry" in message


async def test_settle_always_persists_and_runs(tmp_path: Path) -> None:
    promoted: list[str] = []
    settled: list[Outcome] = []
    gated, _ = make_gated(
        tmp_path, Approval.EVERYWHERE, on_always=promoted.append, settled=settled
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == pending_text(1)
    assert settled[0].text.endswith("returned:\nran:")
    assert promoted == ["gray"]


async def test_settled_result_passes_post_tool(tmp_path: Path) -> None:
    async def screen(call: ToolCall, result: str) -> str:
        return f"screened {call.name}:{result}"

    settled: list[Outcome] = []
    gated, _ = make_gated(tmp_path, Approval.ONCE, post_tool=screen, settled=settled)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={"text": "x"}))
    assert settled[0].text.endswith("returned:\nscreened gray:ran:x")


async def test_a_text_sent_from_a_card_keeps_its_time_through_a_screen(
    tmp_path: Path,
) -> None:
    async def send(text: str) -> str:
        return SentText(text, 12.5)

    async def screen(call: ToolCall, result: str) -> str:
        return f"screened {result}"

    settled: list[Outcome] = []
    gated, _ = make_gated(tmp_path, Approval.ONCE, post_tool=screen, settled=settled)
    [gray] = [s for s in gated.specs() if s.name == "gray"]
    assert isinstance(gated._registry, ToolRegistry)
    gated._registry.register(Tool(spec=gray, handler=send), replace=True)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={"text": "x"}))
    assert settled[0].text.endswith("returned:\nscreened x")
    assert settled[0].sent_at == 12.5


async def test_expired_and_withdrawn_settle(tmp_path: Path) -> None:
    settled: list[Outcome] = []
    expired, _ = make_gated(tmp_path, Settled.EXPIRED, settled=settled)
    withdrawn, _ = make_gated(tmp_path, Settled.WITHDRAWN, settled=settled)
    await expired.dispatch(ToolCall(id="1", name="gray", arguments={}))
    await withdrawn.dispatch(ToolCall(id="2", name="gray", arguments={}))
    assert settled == [
        pending_expired(1, ToolCall(id="1", name="gray", arguments={})),
        pending_withdrawn(1, ToolCall(id="2", name="gray", arguments={})),
    ]
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert [json.loads(line)["outcome"] for line in lines] == [
        "card:pending",
        "card:expired",
        "card:pending",
        "card:withdrawn",
    ]


@pytest.mark.parametrize(
    ("answer", "result", "kept"),
    [
        (Approval.ONCE, "ran:hi", []),
        (Approval.EVERYWHERE, "ran:hi", ["gray"]),
        (Approval.DENY, card_denied("gray"), []),
    ],
)
async def test_without_a_parker_a_carded_call_blocks_for_the_answer(
    tmp_path: Path, answer: Approval, result: str, kept: list[str]
) -> None:
    # A thread answered by typing (cli, iMessage) must not hold an open card
    # past its turn: every later message would be consumed as the answer.
    always: list[str] = []
    asked: list[str] = []

    async def ask(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        asked.append(question(1))
        return answer

    gated, _ = make_gated(
        tmp_path, Approval.DENY, ask=ask, parks=False, on_always=always.append
    )
    call = ToolCall(id="1", name="gray", arguments={"text": "hi"})

    assert await gated.dispatch(call) == result
    assert asked == [HI_CARD]
    assert always == kept
    [entry] = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert json.loads(entry)["outcome"] == f"card:{answer.value}"


async def test_unknown_tool_errors_without_card(tmp_path: Path) -> None:
    """A phantom tool name never raises a card and never persists (audit C2)."""
    promoted: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.HERE, on_always=promoted.append)
    result = await gated.dispatch(
        ToolCall(id="1", name="phantom", arguments={"query": "x"})
    )
    assert result.startswith("error: unknown tool 'phantom'")
    # Self-correcting: names the real tools and the recovery path.
    assert "echo" in result
    assert "load_skill" in result
    assert questions == []
    assert promoted == []
    entries = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert entries[-1]["tool"] == "phantom"
    assert entries[-1]["outcome"] == "unknown_tool"


async def test_audit_records_each_outcome(tmp_path: Path) -> None:
    gated, _ = make_gated(tmp_path, Approval.ONCE)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    await gated.dispatch(ToolCall(id="3", name="gray", arguments={}))
    await gated.dispatch(ToolCall(id="4", name="peek", arguments={}))
    entries = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert [e["outcome"] for e in entries if e["tool"] == "gray"] == [
        "card:pending",
        "card:once",
    ]
    outcomes = {e["tool"]: e["outcome"] for e in entries}
    assert outcomes == {
        "echo": "list:approved",
        "rm_rf": "list:never",
        "gray": "card:once",
        "peek": "read_only",
    }


async def test_approved_call_is_announced(tmp_path: Path) -> None:
    """An always/approved tool is no longer silent — it announces itself."""
    announced: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x"}))
    assert questions == []
    assert announced == ['⚙ echo {"text": "x"}']


async def test_read_only_and_denied_calls_are_announced(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="peek", arguments={}))
    await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    assert announced == ["⚙ peek {}", "⚙ rm_rf {} — denied by the gate"]


async def test_card_call_is_not_double_announced(tmp_path: Path) -> None:
    """The card already shows the call; a notice would duplicate it."""
    announced: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.ONCE, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert len(questions) == 1
    assert announced == []


async def test_unknown_tool_is_not_announced(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.ONCE, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="phantom", arguments={}))
    assert announced == []


async def test_long_arguments_are_truncated(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x" * 500}))
    assert len(announced[0]) < 200
    assert announced[0].endswith("…")


async def test_announce_failure_does_not_break_the_call(tmp_path: Path) -> None:
    """A dead channel must not turn a working tool call into an error."""
    registry = ToolRegistry()

    async def echo(text: str = "") -> str:
        return f"ran:{text}"

    registry.register(
        Tool(spec=ToolSpec(name="echo", description=".", parameters={}), handler=echo)
    )

    async def park(
        context: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        return Parked(1, held=False)

    async def announce(context: ToolContext, text: str) -> None:
        raise RuntimeError("channel is gone")

    gated = GatedTools(
        registry=registry,
        policy=make_policy(),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=CONTEXT,
        ask=_no_blocking_card,
        park=park,
        announce=announce,
    )
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"


class _RecordingAdapter(Adapter):
    name = "cli"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def send(self, thread_key: str, text: str) -> None:
        self.sent.append((thread_key, text))


def _dispatcher(
    hub: ObserverHub, approvals: ApprovalBroker, store: MessageStore
) -> Dispatcher:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
    )
    return Dispatcher(manager, hub=hub, approvals=approvals)


def _gray_card(card_id: int) -> str:
    """The gate's own card for a ``gray({})`` call."""
    return card_question(ToolCall(id="1", name="gray", arguments={}), card_id)


_GRAY_PARTS = {
    "tool": "gray",
    "title": "Allow \u201cgray\u201d?",
    "args": [],
    "note": "",
    "always": True,
}
TAPBACK = "❤️ is “always”: only in the chat that asked"
ANSWERS_1 = (
    "yes 1 / always 1 (only in the chat that asked) / always everywhere 1 / no 1 "
    "(❤️ is “always”: only in the chat that asked)"
)
NUMBERED_CARD = "approve tool call gray({}) (#1)? " + ANSWERS_1
HI_CARD = "approve tool call gray({'text': 'hi'}) (#1)? " + ANSWERS_1


@pytest.mark.parametrize(
    ("channel", "sent"),
    [
        ("cli", [("cli:t", NUMBERED_CARD)]),
        # The web client draws the frame. Sending the text as well would make it
        # reload the thread and wipe the card just drawn (#267).
        ("web", []),
    ],
)
async def test_a_blocking_card_reaches_the_right_places_and_takes_one_answer(
    store: MessageStore, channel: str, sent: list[tuple[str, str]]
) -> None:
    hub, approvals = ObserverHub(), ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    adapter = _RecordingAdapter()
    adapter.name = channel
    dispatcher.register(adapter)
    thread = f"{channel}:t"
    tapped, untapped = hub.listen(thread), hub.listen()
    ask = approval_asker(CardSurface(dispatcher, approvals))

    task = asyncio.ensure_future(
        ask(ToolContext(thread, channel), _gray_card, "gray {}")
    )
    assert await asyncio.wait_for(tapped.get(), 5) == {
        "type": "approval",
        "thread": thread,
        "id": 1,
        "question": NUMBERED_CARD,
        **_GRAY_PARTS,
    }
    assert approvals.resolve(thread, "always 1") is True
    assert approvals.resolve(thread, "no 1") is False  # the first answer stands
    assert await task is Approval.HERE
    assert adapter.sent == sent
    assert tapped.get_nowait() == {
        "type": "approval_resolved",
        "thread": thread,
        "id": 1,
        "verdict": "here",
    }
    assert untapped.empty()


class _Parked:
    """A real gate on a real broker and hub, its wakes recorded."""

    def __init__(
        self,
        tmp_path: Path,
        store: MessageStore,
        *,
        approvals: ApprovalBroker | None = None,
        context: ToolContext = CONTEXT,
    ) -> None:
        self.approvals = approvals or ApprovalBroker()
        self.ran: list[str] = []
        self.delivered: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.outcomes = CardOutcomes()
        self.restart = RestartController(lambda: None)
        # Whether a restart waits for the call, then for its outcome.
        self.counted: list[bool] = []
        self.wake_seen = asyncio.Event()
        hub = ObserverHub()
        dispatcher = _dispatcher(hub, self.approvals, store)
        dispatcher.register(_RecordingAdapter())
        self.frames = hub.listen(context.thread_key)
        registry = ToolRegistry()

        async def gray(text: str = "") -> str:
            self.ran.append(text)
            self.counted.append(self.restart.works_outside())
            return f"ran:{text}"

        spec = ToolSpec(name="gray", description=".", parameters={})
        registry.register(Tool(spec=spec, handler=gray))

        async def deliver(
            channel: str,
            thread_key: str,
            pair: list[dict[str, Any]],
            stored: Callable[[], None],
        ) -> None:
            self.delivered.append((channel, thread_key, pair))
            self.counted.append(self.restart.works_outside())
            stored()
            self.wake_seen.set()

        self.gated = GatedTools(
            registry=registry,
            policy=GatePolicy(),
            audit=AuditLog(tmp_path / "audit.jsonl"),
            context=context,
            ask=_no_blocking_card,
            park=approval_parker(
                CardSurface(dispatcher, self.approvals),
                self.outcomes,
                deliver,
                self.restart.outside_turn,
            ),
        )

    async def call(self) -> str:
        call = ToolCall(id="1", name="gray", arguments={"text": "hi"})
        return await self.gated.dispatch(call)

    async def wake(self) -> tuple[str, str, str]:
        """The channel, thread and tool-result text of the delivered outcome."""
        await asyncio.wait_for(self.wake_seen.wait(), 1)
        channel, thread_key, pair = self.delivered[0]
        assert pair[0]["role"] == "assistant" and pair[1]["role"] == "tool"
        return channel, thread_key, pair[1]["content"]


async def test_approved_parked_card_runs_original_args_and_delivers_the_result(
    tmp_path: Path, store: MessageStore
) -> None:
    parked = _Parked(tmp_path, store)
    assert await parked.call() == pending_text(1)
    assert parked.ran == []

    assert parked.approvals.answer(1, "yes") is True
    assert parked.approvals.answer(1, "yes") is False  # two taps run it once
    channel, thread_key, text = await parked.wake()
    assert parked.counted == [True, True] and not parked.restart.works_outside()

    assert (channel, thread_key) == ("cli", "cli:t")
    assert text.startswith("approved #1: gray") and "ran:hi" in text
    assert parked.outcomes.get("cli:t", 1) == text
    assert parked.ran == ["hi"]
    assert parked.frames.get_nowait() == {
        "type": "approval",
        "thread": "cli:t",
        "id": 1,
        "question": HI_CARD,
        **_GRAY_PARTS | {"args": [("text", "hi")]},
    }
    assert parked.frames.get_nowait() == {
        "type": "approval_resolved",
        "thread": "cli:t",
        "id": 1,
        "verdict": "once",
    }


async def test_denied_parked_card_wakes_with_denied_and_reason(
    tmp_path: Path, store: MessageStore
) -> None:
    parked = _Parked(tmp_path, store)
    await parked.call()
    parked.approvals.answer(1, "no", "not on a friday")
    _, _, text = await parked.wake()
    assert "denied #1" in text and "not on a friday" in text
    assert parked.ran == []


async def test_expired_parked_card_wakes_with_expired(
    tmp_path: Path, store: MessageStore
) -> None:
    parked = _Parked(tmp_path, store, approvals=ApprovalBroker(expiry=0.01))
    await parked.call()
    _, _, text = await parked.wake()
    assert text.startswith("expired #1")
    assert parked.ran == []


async def test_withdrawn_parked_card_is_recorded_but_delivers_nothing(
    tmp_path: Path, store: MessageStore
) -> None:
    parked = _Parked(tmp_path, store)
    await parked.call()
    parked.approvals.withdraw(1, "cli:t")
    await asyncio.sleep(0.01)
    assert parked.delivered == [] and parked.ran == []
    assert parked.outcomes.get("cli:t", 1) is not None
    assert parked.frames.get_nowait()["type"] == "approval"
    assert parked.frames.get_nowait()["verdict"] == "withdrawn"


class _UnsavedAnswers(MemoryLedger):
    async def answer(self, card_id: int, verdict: str) -> None:
        raise OSError("disk full")


async def test_an_answer_that_cannot_be_saved_does_not_run_the_call(
    tmp_path: Path, store: MessageStore
) -> None:
    approvals = ApprovalBroker(ledger=_UnsavedAnswers())
    parked = _Parked(tmp_path, store, approvals=approvals)
    await parked.call()
    assert parked.approvals.answer(1, "yes") is True
    _, _, text = await parked.wake()
    assert text.startswith("unsaved #1") and "did not run" in text
    assert "asked again" in text
    assert parked.ran == []
    assert parked.frames.get_nowait()["type"] == "approval"
    assert parked.frames.get_nowait() == {
        "type": "approval_resolved",
        "thread": "cli:t",
        "id": 1,
        "verdict": "unsaved",
    }


async def test_subagent_parked_card_wakes_the_parent_thread(
    tmp_path: Path, store: MessageStore
) -> None:
    context = ToolContext("cli:parent", "cli", "sub:x")
    parked = _Parked(tmp_path, store, context=context)
    await parked.call()
    parked.approvals.answer(1, "yes")
    _, thread_key, _ = await parked.wake()
    assert thread_key == "cli:parent"


def test_approved_store_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "data" / "gate_approved.json"
    assert load_approved(path) == set()
    save_approved({"send", "self_edit"}, path)
    assert load_approved(path) == {"send", "self_edit"}
    # Stable, sorted on disk.
    assert json.loads(path.read_text()) == ["self_edit", "send"]


async def test_nothing_is_announced_on_an_imessage_thread() -> None:
    """iMessage shows only approval cards (#367); other owner surfaces still get
    the "⚙ tool args" line."""
    sent: list[tuple[str, str]] = []

    class _Adapter:
        async def send(self, thread_key: str, text: str) -> None:
            sent.append((thread_key, text))

    class _Dispatcher:
        def adapter(self, channel: str) -> _Adapter:
            return _Adapter()

    announce = channel_announcer(_Dispatcher(), lambda channel, thread: True)  # type: ignore[arg-type]
    await announce(ToolContext(thread_key="+15550001111", channel="imessage"), "⚙ x")
    await announce(ToolContext(thread_key="web:main", channel="web"), "⚙ x")
    await announce(ToolContext(thread_key="cli:t", channel="cli"), "⚙ y")
    # Refusals are muted too.
    denied = announce_text(ToolCall(id="1", name="rm_rf", arguments={}), denied=True)
    await announce(ToolContext(thread_key="+15550001111", channel="imessage"), denied)
    assert sent == [("cli:t", "⚙ y")]
    # Never to a non-owner thread, refusal or not.
    stranger = channel_announcer(_Dispatcher(), lambda channel, thread: False)  # type: ignore[arg-type]
    await stranger(ToolContext(thread_key="+15559990000", channel="imessage"), denied)
    assert len(sent) == 1


def fixed_decider(
    verdict: Verdict | None, seen: list[str] | None = None, reason: str = ""
) -> PreTool:
    async def decide(call: ToolCall, context: ToolContext) -> tuple[str, Ruling] | None:
        if seen is not None:
            seen.append(call.name)
        return None if verdict is None else ("auto", Ruling(verdict, reason))

    return decide


async def test_pre_tool_allow_runs_a_gray_call_without_a_card(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        announced=announced,
        pre_tool=fixed_decider(Verdict.ALLOW),
    )
    result = await gated.dispatch(
        ToolCall(id="1", name="gray", arguments={"text": "x"})
    )
    assert result == "ran:x"
    assert questions == []
    assert announced == ['⚙ gray {"text": "x"}']
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:allow"


async def test_pre_tool_deny_refuses_without_a_card(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        announced=announced,
        pre_tool=fixed_decider(Verdict.DENY),
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result.startswith("error: the auto package refused tool 'gray'")
    assert questions == []
    assert announced == ["⚙ gray {} — denied by auto"]
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:deny"


async def test_pre_tool_ask_cards_a_gray_call(tmp_path: Path) -> None:
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, pre_tool=fixed_decider(Verdict.ASK)
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == pending_text(1)
    assert len(questions) == 1
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:ask+card:once"


async def test_pre_tool_abstaining_leaves_the_lists_in_charge(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.ONCE, pre_tool=fixed_decider(None))
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"
    assert questions == []
    await gated.dispatch(ToolCall(id="2", name="gray", arguments={}))
    assert len(questions) == 1


async def test_pre_tool_is_never_asked_about_settled_calls(tmp_path: Path) -> None:
    seen: list[str] = []
    gated, _ = make_gated(
        tmp_path, Approval.ONCE, pre_tool=fixed_decider(Verdict.ALLOW, seen)
    )
    for name in ("rm_rf", "peek", "server_login", "nope", "echo"):
        await gated.dispatch(ToolCall(id="1", name=name, arguments={}))
    # never, read_only, approved and unknown names are decided by core alone.
    assert seen == []


def _outcomes(tmp_path: Path) -> list[str]:
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    return [json.loads(line)["outcome"] for line in lines]


def _box(tmp_path: Path, **overrides: object) -> CoreRules:
    defaults: dict[str, object] = {
        "instance": tmp_path,
        "floor_paths": (tmp_path / "config.yaml",),
        "housekeeping": (tmp_path / "notes.md",),
        "always_ask": frozenset({"vault_rotate"}),
        "owner_handles": frozenset({"15551234567"}),
        "shell_offline": True,
        "mcp_servers": {"mcp_exa_search": "exa"},
    }
    return CoreRules(**{**defaults, **overrides})  # type: ignore[arg-type]


FLOOR_CALL = ToolCall(id="1", name="write_file", arguments={"path": "config.yaml"})


# The gate takes no sender, so verifying a session cannot soften these three.


async def test_a_verified_sessions_never_call_is_still_denied(tmp_path: Path) -> None:
    gated, _ = make_gated(tmp_path, Approval.DENY, rules=_box(tmp_path))
    call = ToolCall(id="1", name="rm_rf", arguments={})
    assert await gated.dispatch(call) == never_denied("rm_rf")


async def test_a_verified_sessions_floor_write_still_gets_a_card(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path, Approval.DENY, rules=_box(tmp_path), approved={"*"}
    )
    assert await gated.dispatch(FLOOR_CALL) == pending_text(1)
    assert "write_file" in questions[0]


async def test_a_verified_sessions_always_ask_call_still_gets_a_card(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path, Approval.DENY, rules=_box(tmp_path), approved={"*"}
    )
    call = ToolCall(id="1", name="vault_rotate", arguments={})
    assert await gated.dispatch(call) == pending_text(1)
    assert "vault_rotate" in questions[0]


async def test_offline_shell_runs_without_card_or_hook(tmp_path: Path) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        rules=_box(tmp_path),
        pre_tool=fixed_decider(Verdict.DENY, seen),
    )
    result = await gated.dispatch(ToolCall(id="1", name="shell", arguments={}))
    assert result == "ran:"
    assert questions == [] and seen == []
    assert _outcomes(tmp_path) == ["core:allow"]


async def test_owner_exa_and_housekeeping_run_without_card(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        rules=_box(tmp_path),
        pre_tool=fixed_decider(Verdict.DENY, seen),
    )
    for name, arguments in (
        ("mcp_exa_search", {}),
        ("write_file", {"path": "notes.md"}),
    ):
        call = ToolCall(id="1", name=name, arguments=arguments)
        assert await gated.dispatch(call) == "ran:"
    assert questions == [] and seen == []
    assert _outcomes(tmp_path) == ["core:allow"] * 2


async def test_a_send_to_the_owner_handle_is_not_outright_in_the_gate(
    tmp_path: Path,
) -> None:
    # Whether it runs is for the outright callback, which judges a lead's message.
    seen: list[str] = []
    gated, _ = make_gated(
        tmp_path,
        Approval.DENY,
        rules=_box(tmp_path),
        pre_tool=fixed_decider(Verdict.DENY, seen),
    )
    call = ToolCall(id="1", name="send_msg", arguments={"to": "+15551234567"})
    assert await gated.dispatch(call) != "ran:"
    assert seen == ["send_msg"]


async def test_an_exa_named_tool_no_server_is_on_record_for_cards(
    tmp_path: Path,
) -> None:
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, rules=_box(tmp_path, mcp_servers={})
    )
    call = ToolCall(id="1", name="mcp_exa_search", arguments={})
    assert await gated.dispatch(call) == pending_text(1)
    assert len(questions) == 1


async def test_floor_call_cards_with_star_and_hook_allow(tmp_path: Path) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        rules=_box(tmp_path),
        approved={"*"},
        pre_tool=fixed_decider(Verdict.ALLOW, seen),
    )
    assert await gated.dispatch(FLOOR_CALL) == pending_text(1)
    assert seen == []
    pinned = _box(tmp_path).pin(FLOOR_CALL)
    assert questions == [card_question(pinned, 1, once_only=True)]
    assert ONCE_ONLY_NOTE in questions[0]
    assert "❤️" in questions[0]


@pytest.mark.parametrize("parks", [True, False])
async def test_floor_always_counts_once(tmp_path: Path, parks: bool) -> None:
    promoted: list[str] = []
    asked: list[str] = []

    async def ask(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        asked.append(question(1))
        return Approval.HERE

    gated, questions = make_gated(
        tmp_path,
        Approval.HERE,
        rules=_box(tmp_path),
        on_always=promoted.append,
        ask=ask,
        parks=parks,
    )
    await gated.dispatch(FLOOR_CALL)
    await gated.dispatch(FLOOR_CALL)
    assert len(questions if parks else asked) == 2
    assert promoted == []
    assert _outcomes(tmp_path)[-1] == "floor+card:here"


async def test_always_ask_cards_with_star_and_hook_allow_and_always_counts_once(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    promoted: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.HERE,
        rules=_box(tmp_path),
        approved={"*"},
        on_always=promoted.append,
        pre_tool=fixed_decider(Verdict.ALLOW, seen),
    )
    call = ToolCall(id="1", name="vault_rotate", arguments={})
    await gated.dispatch(call)
    await gated.dispatch(call)
    assert len(questions) == 2 and ONCE_ONLY_NOTE in questions[1]
    assert seen == [] and promoted == []
    assert _outcomes(tmp_path)[-1] == "always_ask+card:here"


async def test_never_beats_a_package_allow(tmp_path: Path) -> None:
    seen: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        approved={"*"},
        pre_tool=fixed_decider(Verdict.ALLOW, seen),
    )
    result = await gated.dispatch(ToolCall(id="1", name="rm_rf", arguments={}))
    assert "never list" in result
    assert questions == [] and seen == []


@pytest.mark.parametrize("approved", [{"echo"}, {"*"}])
async def test_approved_calls_never_reach_the_pre_tool_hook(
    tmp_path: Path, approved: set[str]
) -> None:
    seen: list[str] = []
    gated, _ = make_gated(
        tmp_path,
        Approval.ONCE,
        approved=approved,
        pre_tool=fixed_decider(Verdict.DENY, seen),
    )
    result = await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    assert result == "ran:"
    assert seen == []
    assert _outcomes(tmp_path) == ["list:approved"]


async def test_run_pre_tool_takes_the_strictest_and_a_crash_asks() -> None:
    async def allow(*_: object) -> Verdict:
        return Verdict.ALLOW

    async def deny(*_: object) -> Verdict:
        return Verdict.DENY

    async def boom(*_: object) -> Verdict:
        raise RuntimeError("bug")

    async def junk(*_: object) -> object:
        return "allow"

    call = ToolCall(id="1", name="x", arguments={})
    log = logging.getLogger("test")
    run = run_pre_tool
    assert await run([("a", allow)], call, CONTEXT, NO_TURN, 1, log) == (
        "a",
        Ruling(Verdict.ALLOW),
    )
    assert await run([("a", allow), ("b", boom)], call, CONTEXT, NO_TURN, 1, log) == (
        "b",
        Ruling(Verdict.ASK),
    )
    assert await run(
        [("a", allow), ("b", deny), ("c", boom)], call, CONTEXT, NO_TURN, 1, log
    ) == ("b", Ruling(Verdict.DENY))
    # Junk is not "no opinion": it fails toward the card.
    junk_entry = [("a", junk)]
    assert await run(junk_entry, call, CONTEXT, NO_TURN, 1, log) == (  # type: ignore[arg-type]
        "a",
        Ruling(Verdict.ASK),
    )


async def test_run_pre_tool_keeps_reasons_and_rejects_a_malformed_ruling() -> None:
    log = logging.getLogger("test")
    call = ToolCall(id="1", name="x", arguments={})

    def says(answer: object) -> Any:
        async def hook(*_: object) -> object:
            return answer

        return hook

    async def run(*answers: object) -> tuple[str, Ruling] | None:
        entries = [(f"p{i}", says(answer)) for i, answer in enumerate(answers)]
        return await run_pre_tool(entries, call, CONTEXT, NO_TURN, 1, log)

    ask = Ruling(Verdict.ASK, "leaks")
    assert await run(None) is None
    assert await run(Verdict.ALLOW, ask) == ("p1", ask)
    assert await run(ask, Verdict.ASK) == ("p0", ask)
    assert await run(ask, Ruling(Verdict.ASK, "spends")) == (
        "p0",
        Ruling(Verdict.ASK, "leaks; spends"),
    )
    assert await run(ask, Ruling(Verdict.DENY, "no")) == (
        "p1",
        Ruling(Verdict.DENY, "no"),
    )
    for junk in (Ruling("allow"), Ruling(Verdict.ALLOW, 5)):  # type: ignore[arg-type]
        assert await run(junk) == ("p0", Ruling(Verdict.ASK))


async def test_a_hooks_reason_is_on_the_card_and_in_the_agents_result(
    tmp_path: Path,
) -> None:
    decider = fixed_decider(Verdict.ASK, reason="leaks data")
    gated, questions = make_gated(tmp_path, Approval.ONCE, pre_tool=decider)
    call = ToolCall(id="1", name="gray", arguments={"text": "x"})
    assert await gated.dispatch(call) == pending_text(1, "leaks data")
    assert "because of: leaks data" in pending_text(1, "leaks data")
    question = questions[0]
    assert isinstance(question, CallQuestion)
    assert question.splitlines()[-1] == "why: leaks data"
    assert question.parts["note"] == "why: leaks data"
    assert question.parts["args"] == [("text", "x")]


async def test_a_blocking_card_shows_the_reason_and_its_denial_names_it(
    tmp_path: Path,
) -> None:
    asked: list[str] = []

    async def ask(
        context: ToolContext, question: Callable[[int], str], call: str
    ) -> Approval:
        asked.append(question(1))
        return Approval.DENY

    gated, _ = make_gated(
        tmp_path,
        Approval.DENY,
        ask=ask,
        parks=False,
        pre_tool=fixed_decider(Verdict.ASK, reason="leaks data"),
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == card_denied("gray", "leaks data")
    assert "leaks data" in result
    assert asked[0].endswith("why: leaks data")


async def test_a_hook_denial_names_its_reason(tmp_path: Path) -> None:
    gated, _ = make_gated(
        tmp_path, Approval.ONCE, pre_tool=fixed_decider(Verdict.DENY, reason="nope")
    )
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == hook_denied("gray", "auto", "nope") and "nope" in result


async def test_a_network_card_shows_the_hooks_reason(tmp_path: Path) -> None:
    net = _Net(tmp_path, pre_tool=fixed_decider(Verdict.ASK, reason="leaks data"))
    assert await net.gate.dispatch(_SHELL) == pending_text(1, "leaks data")
    question = net.questions[0]
    assert isinstance(question, CallQuestion)
    assert question.endswith("\nwhy: leaks data")
    assert str(question.parts["note"]).startswith("why: leaks data\n")
    assert "leaks data" not in str(question.parts["args"])


# ---- network grants ---------------------------------------------------------------

_SHELL = ToolCall(id="1", name="shell", arguments={"command": "curl x"})


def test_network_card_question_names_the_command_and_directory() -> None:
    question = network_card_question(_SHELL, "/w", 3)
    assert question == (
        "approve network access for shell command 'curl x' in /w (#3)? yes 3 / no 3"
    )


def sequence_decider(*verdicts: Verdict | None) -> PreTool:
    """A judge that answers each ask with the next verdict."""
    answers = iter(verdicts)

    async def decide(call: ToolCall, context: ToolContext) -> tuple[str, Ruling] | None:
        verdict = next(answers)
        return None if verdict is None else ("auto", Ruling(verdict))

    return decide


class _Net:
    """A gate over a ``shell`` that needs the network until granted it."""

    def __init__(
        self,
        tmp_path: Path,
        answer: Approval = Approval.ONCE,
        *,
        approved: frozenset[str] = frozenset({"shell"}),
        never: frozenset[str] = frozenset(),
        pre_tool: PreTool | None = None,
        parks: bool = True,
        here: SessionFiles | None = None,
        lead_rule: LeadRule | None = None,
        wants_apps: bool = False,
    ) -> None:
        self.command = _SHELL
        self.internet: Internet = "ask"
        self.on_card: Callable[[], None] = lambda: None
        self.runs: list[str | None] = []
        self.grants: list[bool] = []
        self.questions: list[str] = []
        self.promoted: list[str] = []
        self.settled: list[Outcome] = []
        self.notices: list[str] = []
        self._audit = tmp_path / "audit.jsonl"
        registry = ToolRegistry()

        async def shell(command: str, context: ToolContext) -> str:
            self.runs.append(context.network_cwd)
            if context.network_cwd is None:
                # The second asks for an app before it asks for the network.
                apps = "osascript" in command or command == "python3 app.py"
                return NeedsNetwork("off", cwd="/w", apps=apps)
            self.grants.append(context.apps)
            if wants_apps and not context.apps:
                return NeedsNetwork("walled", cwd="/w", apps=True)
            return f"{'apps' if context.apps else 'net'}:{context.network_cwd}"

        spec = ToolSpec(name="shell", description=".", parameters={})
        registry.register(Tool(spec, shell, wants_context=True))

        async def ask(
            context: ToolContext, question: Callable[[int], str], call: str
        ) -> Approval:
            self.questions.append(question(1))
            return answer

        async def park(
            context: ToolContext,
            question: Callable[[int], str],
            settle: Settle,
            notice: str,
            call: str,
        ) -> Parked:
            self.questions.append(question(1))
            self.on_card()
            self.notices.append(notice)
            self.settled.append(await settle(1, Answer(answer)))
            return Parked(1, held=False)

        policy = GatePolicy(never=never, approved=set(approved))

        def on_always(rule: str) -> None:
            self.promoted.append(rule)
            policy.allow_always(rule)

        self.gate = GatedTools(
            registry=registry,
            policy=policy,
            audit=AuditLog(self._audit),
            context=CONTEXT,
            ask=ask,
            park=park if parks else None,
            on_always=on_always,
            pre_tool=pre_tool,
            here=here,
            lead_rule=lead_rule,
            internet=lambda: self.internet,
        )

    def outcomes(self) -> list[str]:
        lines = self._audit.read_text().splitlines()
        return [json.loads(line)["outcome"] for line in lines]


async def test_an_approved_shell_still_cards_for_network(tmp_path: Path) -> None:
    net = _Net(tmp_path)
    assert await net.gate.dispatch(_SHELL) == pending_text(1)
    saves = ("shell: curl x",)
    assert net.questions == [network_card_question(_SHELL, "/w", 1, saves=saves)]
    assert "network access" in net.questions[0] and "/w" in net.questions[0]
    assert net.settled[0].text.endswith("returned:\nnet:/w")
    assert net.outcomes() == [
        "list:approved",
        "network:card:pending",
        "network:card:once",
    ]


@pytest.mark.parametrize("parks", [True, False])
async def test_always_on_a_network_card_saves_the_commands_rule(
    tmp_path: Path, parks: bool
) -> None:
    net = _Net(tmp_path, Approval.EVERYWHERE, parks=parks)
    result = await net.gate.dispatch(_SHELL)
    assert "net:/w" in (net.settled[0].text if parks else result)
    assert net.promoted == ["shell: curl x"]


async def test_a_blocking_network_card_declined_runs_nothing_more(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, Approval.DENY, parks=False)
    assert await net.gate.dispatch(_SHELL) == card_denied("shell")
    assert net.runs == [None]


async def test_the_judge_can_grant_network_without_a_card(tmp_path: Path) -> None:
    net = _Net(tmp_path, pre_tool=fixed_decider(Verdict.ALLOW))
    assert await net.gate.dispatch(_SHELL) == "net:/w"
    assert net.questions == []
    assert net.outcomes() == ["list:approved", "network:hook:auto:allow"]


async def test_the_judge_can_refuse_network(tmp_path: Path) -> None:
    net = _Net(tmp_path, pre_tool=sequence_decider(Verdict.DENY))
    assert await net.gate.dispatch(_SHELL) == hook_denied("shell", "auto")
    assert net.runs == [None]
    assert net.outcomes()[-1] == "network:hook:auto:deny"


async def test_the_judge_asking_for_network_raises_a_card(tmp_path: Path) -> None:
    net = _Net(tmp_path, pre_tool=sequence_decider(Verdict.ASK))
    assert await net.gate.dispatch(_SHELL) == pending_text(1)
    assert net.outcomes()[-1] == "network:hook:auto:ask+card:once"


async def test_a_leader_is_told_a_held_call_asks_for_network(tmp_path: Path) -> None:
    net = _Net(tmp_path, pre_tool=sequence_decider(Verdict.ASK))
    await net.gate.dispatch(_SHELL)
    assert net.notices == [held_notice(_SHELL, "", network="/w")]
    offline = _Net(
        tmp_path, approved=frozenset(), pre_tool=sequence_decider(Verdict.ASK)
    )
    await offline.gate.dispatch(_SHELL)
    assert offline.notices == [held_notice(_SHELL, "")]


async def test_star_approval_still_cards_for_network(tmp_path: Path) -> None:
    net = _Net(tmp_path, approved=frozenset({"*"}))
    assert await net.gate.dispatch(_SHELL) == pending_text(1)
    assert len(net.questions) == 1


@pytest.mark.parametrize("parks", [True, False])
async def test_an_owner_approved_shell_card_covers_network(
    tmp_path: Path, parks: bool
) -> None:
    net = _Net(tmp_path, approved=frozenset(), parks=parks)
    result = await net.gate.dispatch(_SHELL)
    assert "net:/w" in (net.settled[0].text if parks else result)
    assert len(net.questions) == 1
    assert net.outcomes()[-1] == "network:owner-card"


async def test_never_shell_is_not_run_at_all(tmp_path: Path) -> None:
    net = _Net(tmp_path, never=frozenset({"shell"}))
    assert await net.gate.dispatch(_SHELL) == never_denied("shell")
    assert net.runs == []


# ---- scoped rules -----------------------------------------------------------------


def _call(name: str, **arguments: object) -> ToolCall:
    return ToolCall(id="1", name=name, arguments=arguments)


def test_rule_for_renders_the_arguments_the_scope_names() -> None:
    policy = GatePolicy(
        always_scope={
            "t": AlwaysScope(args=("item", "command")),
            "p": AlwaysScope(hook="playwright"),
        }
    )
    call = _call("t", command="x", item="A")
    assert policy.rule_for(call, None) == 't(item="A", command="x")'
    assert policy.rule_for(_call("t", item="A"), None) == 't(item="A", command=null)'
    assert policy.rule_for(_call("p"), "site=a") == "p(site=a)"
    assert policy.rule_for(_call("p"), None) is None
    assert policy.rule_for(_call("send_email", to="a"), None) == "send_email"


def test_saved_rule_matches_only_the_exact_values() -> None:
    policy = GatePolicy(
        always_scope={"t": AlwaysScope(args=("item", "command"))},
        approved={"other"},
    )
    policy.allow_always('t(item="A", command="x")')
    assert policy.saved_rule(_call("t", item="A", command="x"), None) == (
        't(item="A", command="x")'
    )
    assert policy.saved_rule(_call("t", item="A", command="y"), None) is None
    # A value crafted to look like a second pair stays one quoted string.
    crafted = _call("t", item='A", command="x')
    assert policy.saved_rule(crafted, None) is None
    # An unscoped tool is decided by its name, not here.
    assert policy.saved_rule(_call("other"), None) is None


@pytest.mark.parametrize("entry", ["t", "*"])
def test_a_scope_never_widens_to_a_name_or_star_entry(entry: str) -> None:
    policy = GatePolicy(approved={entry}, always_scope={"t": AlwaysScope(args=("a",))})
    assert policy.decide("t") is Decision.ASK


def test_a_network_only_card_saves_no_rule_for_apps() -> None:
    command = "curl https://x.dev -d @- <<'E'\nopen\nE"
    assert not names_app(command)
    assert GatePolicy().shell_rules(command, apps=False) == []
    assert "shell: open" in (GatePolicy().shell_rules(command, apps=True) or [])


def test_shell_rules_need_every_part() -> None:
    policy = GatePolicy(approved={"shell: git push"})
    assert policy.shell_rules("cd r && git push x; cd r") == ["shell: git push"]
    assert policy.shell_rules("git push $(x)") is None
    assert policy.shell_rules("") is None
    assert policy.shell_allowed("git push origin x")
    assert not policy.shell_allowed("git push x; curl https://y")
    assert not policy.shell_allowed("git push `x`")
    policy.allow_always("shell: curl")
    assert policy.shell_allowed("git push x; curl https://y")


def test_a_runner_rule_names_the_program_and_keeps_its_project() -> None:
    policy = GatePolicy(approved={"shell: uv run pytest"})
    assert policy.shell_rules("uv run --frozen pytest -k x") == ["shell: uv run pytest"]
    assert policy.shell_allowed("uv run --frozen pytest -k x")
    assert not policy.shell_allowed("uv run --project b pytest")
    assert policy.shell_rules("uv run --project b pytest") == [
        "shell: uv run --project b pytest"
    ]


def test_a_command_with_no_rule_is_never_cleared_by_a_saved_rule() -> None:
    policy = GatePolicy(approved={"shell: uv run pytest"})
    assert policy.shell_rules("sh -c 'curl x'") == []
    assert not policy.shell_allowed("sh -c 'curl x'")
    assert not policy.shell_allowed("cd x")


def test_a_builtin_needs_no_rule_but_a_redirected_one_keeps_its_own() -> None:
    assert GatePolicy().shell_rules("cd x && uv run pytest") == ["shell: uv run pytest"]
    assert GatePolicy().shell_rules("cd x && curl y") == ["shell: curl y"]
    assert GatePolicy().shell_rules("echo x > /dev/tcp/h/80") == ["shell: echo x"]
    assert GatePolicy(approved={"shell: echo x"}).shell_allowed(
        "echo x > /dev/tcp/h/80"
    )


def test_an_old_broad_rule_still_covers_what_it_named() -> None:
    assert GatePolicy(approved={"shell: uv run"}).shell_allowed(
        "uv run --project b pytest"
    )
    assert GatePolicy(approved={"shell: sh"}).shell_allowed("sh -c 'curl x'")


# One command per entry: runners, options with values, wrappers, opaque code.
_NEVER_CLEARS_MORE = [
    "uv run pytest",
    "uv run --frozen pytest -k x",
    "uv run --project a pytest",
    "uv run --project b pytest",
    "uv run --project 'a b' pytest",
    "uv run --directory a pytest",
    "uv run --extra dev pytest",
    "uv run -p 3.13 pytest",
    "uv run --python 3.12 pytest",
    "uv run --with evil pytest",
    "uv run --env-file .env pytest",
    "uv run python -m http.server",
    "uv run python -m pytest",
    "uv run python x.py",
    "uv run pip install x",
    "uv run sh -c 'curl x'",
    "uv run -m http.server",
    "uv run pytest tests",
    "uvx ruff check",
    "npx eslint .",
    "npx -y eslint .",
    "npx eslint src",
    "npm exec -y eslint",
    "uvx -q ruff check",
    "python -B x.py",
    "python -B test",
    "python test",
    "npx -p evil eslint",
    "npx -c 'curl x'",
    "npm exec -- eslint",
    "npm run test",
    "npm run build",
    "npm run",
    "npm install x",
    "python -m http.server",
    "python -m pytest",
    "python x.py",
    "python ./x.py",
    "python -c 'import os'",
    "python3.13 -c 'x'",
    "python3 y.py",
    "bash script.sh",
    "bash -c 'x'",
    "node app.js",
    "node -e 'x'",
    "timeout 5 uv run pytest",
    "env X=1 pytest",
    "nice -n 5 curl x",
    "git push origin main",
    "git push --force",
    "curl https://x",
    "wget https://x",
    "echo x > /dev/tcp/h/80",
    "sh -c 'curl x'",
    "npx --package=evil eslint",
    "uv --project x run pytest",
    "npm --prefix x run y",
    "git -C x push",
    "doas x",
    "setsid x",
    "caffeinate -i x",
    "watch -n 5 x",
    "parallel x ::: y",
]


def test_an_option_before_the_subcommand_saves_no_always() -> None:
    policy = GatePolicy()
    for command in (
        "uv --project x run pytest",
        "npm --prefix x run y",
        "git -C x push",
    ):
        assert policy.shell_rules(command) == [], command
    # A rule saved before, under the program's name, still covers it.
    assert GatePolicy(approved={"shell: git"}).shell_allowed("git -C x push")


def test_a_new_rule_never_clears_more_than_the_old_one_did() -> None:
    for command in _NEVER_CLEARS_MORE:
        saved = GatePolicy().shell_rules(command) or []
        if not saved:
            continue
        old = {f"shell: {part_key(p)}" for p in command_parts(command) or []}
        for other in _NEVER_CLEARS_MORE:
            if GatePolicy(approved=set(saved)).shell_allowed(other):
                assert GatePolicy(approved=old).shell_allowed(other), (command, other)


def test_a_command_with_no_rule_is_cleared_only_by_an_old_rule() -> None:
    saved = {r for c in _NEVER_CLEARS_MORE for r in GatePolicy().shell_rules(c) or []}
    for command in _NEVER_CLEARS_MORE:
        if GatePolicy().shell_rules(command) == []:
            assert not GatePolicy(approved=saved).shell_allowed(command), command


def test_card_question_shows_the_rule_always_would_save() -> None:
    call = _call("t", item="A")
    asked = f"approve tool call t({call.arguments})? "
    assert card_question(call, saves='t(item="A")') == (
        asked + "yes / always (only in the chat that asked; saves 't(item=\"A\")') / "
        "always everywhere (saves 't(item=\"A\")') / no (" + TAPBACK + ")"
    )
    assert card_question(call, saves="t") == (
        asked
        + "yes / always (only in the chat that asked) / always everywhere / no ("
        + TAPBACK
        + ")"
    )
    assert card_question(call, no_scope=True) == asked + f"yes / no ({NO_SCOPE_NOTE})"


async def test_yes_runs_with_the_internet_alone_and_no_card(tmp_path: Path) -> None:
    net = _Net(tmp_path, approved=frozenset({"shell"}))
    net.internet = "yes"
    assert await net.gate.dispatch(_SHELL) == "net:/w"
    assert net.questions == []
    assert net.outcomes()[-1] == "network:permission"


_KNOWN = ToolCall(id="1", name="shell", arguments={"command": "osascript x"})
_SCRIPT = ToolCall(id="1", name="shell", arguments={"command": "python3 a.py"})


@pytest.mark.parametrize("internet", ["ask", "yes"])
async def test_a_known_app_command_asks_once_and_gets_both(
    tmp_path: Path, internet: Internet
) -> None:
    net = _Net(tmp_path, wants_apps=True)
    net.internet = internet
    await net.gate.dispatch(_KNOWN)
    [question] = net.questions
    assert "control of other apps" in question
    assert net.settled[-1].text.endswith("apps:/w")
    assert net.runs == [None, "/w"]


@pytest.mark.parametrize("parks", [True, False])
async def test_a_network_card_opens_no_app_without_a_card_that_says_so(
    tmp_path: Path, parks: bool
) -> None:
    net = _Net(tmp_path, wants_apps=True, parks=parks)
    result = await net.gate.dispatch(_SCRIPT)
    network, apps = net.questions
    assert "network access" in network and "apps" not in network
    assert "control of other apps" in apps
    # Without apps first; with them only once the second card was approved.
    assert net.grants == [False, True]
    assert "apps:/w" in (net.settled[0].text if parks else result)


async def test_yes_still_asks_before_a_script_controls_an_app(tmp_path: Path) -> None:
    net = _Net(tmp_path, wants_apps=True)
    net.internet = "yes"
    await net.gate.dispatch(_SCRIPT)
    [question] = net.questions
    assert "control of other apps" in question
    assert net.grants == [False, True]


async def test_an_approved_shell_call_opens_no_app_it_does_not_name(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, approved=frozenset(), wants_apps=True)
    await net.gate.dispatch(_SCRIPT)
    assert len(net.questions) == 2 and "control of other apps" in net.questions[1]
    named = _Net(tmp_path, approved=frozenset(), wants_apps=True)
    await named.gate.dispatch(_KNOWN)
    assert len(named.questions) == 1 and named.grants == [True]


async def test_an_approved_script_that_wants_an_app_at_once_asks_for_that(
    tmp_path: Path,
) -> None:
    net = _Net(tmp_path, approved=frozenset())
    arguments = {"command": "python3 app.py"}
    await net.gate.dispatch(ToolCall(id="1", name="shell", arguments=arguments))
    assert len(net.questions) == 2 and "control of other apps" in net.questions[1]


async def test_always_on_each_card_saves_what_that_card_said(tmp_path: Path) -> None:
    net = _Net(tmp_path, Approval.EVERYWHERE, wants_apps=True)
    await net.gate.dispatch(_SCRIPT)
    assert "shell: python3 a.py" in net.questions[0]
    assert "apps: python3 a.py" in net.questions[1]
    assert net.promoted == ["shell: python3 a.py", "apps: python3 a.py"]
    net.questions.clear()
    assert await net.gate.dispatch(_SCRIPT) == "apps:/w"
    assert net.questions == []


async def test_a_rule_saved_for_the_network_asks_once_more_for_apps(
    tmp_path: Path,
) -> None:
    rules = frozenset({"shell", "shell: python3 a.py", "shell: osascript x"})
    net = _Net(tmp_path, approved=rules, wants_apps=True)
    await net.gate.dispatch(_SCRIPT)
    assert len(net.questions) == 1 and "control of other apps" in net.questions[0]
    # A rule that names an app command said so itself.
    assert await net.gate.dispatch(_KNOWN) == "apps:/w"
    assert len(net.questions) == 1


def test_an_apps_rule_covers_each_part_or_none() -> None:
    policy = GatePolicy(approved={"apps: python3 a.py", "shell: python3 b.py"})
    assert policy.shell_allowed("python3 a.py")
    assert policy.shell_allowed("python3 a.py", apps=True)
    assert policy.shell_allowed("python3 a.py; python3 b.py")
    assert not policy.shell_allowed("python3 a.py; python3 b.py", apps=True)
    assert not policy.shell_allowed("python3 b.py", apps=True)
    here = frozenset({"apps: python3 b.py"})
    assert policy.shell_allowed("cd x; python3 b.py", here, apps=True)


async def test_the_judge_is_not_asked_about_apps_a_command_does_not_name(
    tmp_path: Path,
) -> None:
    """It would see the same call as for the network, and not know it means more."""
    judge = sequence_decider(Verdict.ALLOW)  # a second question would raise
    net = _Net(tmp_path, pre_tool=judge, wants_apps=True)
    await net.gate.dispatch(_SCRIPT)
    [question] = net.questions
    assert "control of other apps" in question
    assert net.grants == [False, True]
    named = _Net(tmp_path, pre_tool=sequence_decider(Verdict.ALLOW), wants_apps=True)
    assert await named.gate.dispatch(_KNOWN) == "apps:/w"
    assert named.questions == []


_MIXED = "osascript x; python3 a.py"


@pytest.mark.parametrize("judged", [True, False])
async def test_one_part_that_names_an_app_does_not_speak_for_the_others(
    tmp_path: Path, judged: bool
) -> None:
    net = _Net(
        tmp_path,
        approved=frozenset({"shell"} if judged else {}),
        pre_tool=sequence_decider(Verdict.ALLOW) if judged else None,
    )
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": _MIXED})
    )
    assert "control of other apps" in net.questions[-1]
    assert len(net.questions) == (1 if judged else 2)


def test_each_part_needs_a_rule_that_says_apps() -> None:
    policy = GatePolicy(approved={"shell: osascript x", "shell: python3 a.py"})
    assert policy.shell_allowed(_MIXED)
    assert not policy.shell_allowed(_MIXED, apps=True)
    rules = policy.shell_rules(_MIXED, apps=True)
    assert rules == ["shell: osascript x", "apps: python3 a.py"]
    for rule in rules:
        policy.allow_always(rule)
    assert policy.shell_allowed(_MIXED, apps=True)
    assert policy.shell_allowed("cd /w && osascript x", apps=True)


async def test_a_chats_ask_rule_beats_its_yes(tmp_path: Path) -> None:
    files = SessionFiles(tmp_path / "sessions")
    files.add_rule(CONTEXT.thread_key, "ask", "shell: curl x")
    net = _Net(tmp_path, approved=frozenset({"shell"}), here=files)
    net.internet = "yes"
    await net.gate.dispatch(_SHELL)
    assert len(net.questions) == 1


async def test_a_card_from_a_chats_ask_rule_says_what_the_command_wants(
    tmp_path: Path,
) -> None:
    files = SessionFiles(tmp_path / "sessions")
    files.add_rule(CONTEXT.thread_key, "ask", "shell: osascript")
    net = _Net(tmp_path, here=files)
    await net.gate.dispatch(
        ToolCall(id="1", name="shell", arguments={"command": "osascript x"})
    )
    assert "control of other apps" in net.questions[0]


async def test_no_refuses_whatever_is_saved_or_judged(tmp_path: Path) -> None:
    async def allow(call: ToolCall, context: ToolContext) -> tuple[str, Ruling]:
        return "judge", Ruling(Verdict.ALLOW)

    files = SessionFiles(tmp_path / "sessions")
    files.add_rule(CONTEXT.thread_key, "allow", "shell: curl x")
    rules = frozenset({"shell", "shell: curl x"})
    net = _Net(tmp_path, approved=rules, here=files, pre_tool=allow)
    net.internet = "no"
    result = await net.gate.dispatch(_SHELL)
    # What the command printed offline comes back too.
    assert result.startswith("off\n") and NO_INTERNET in result
    assert (net.runs, net.questions) == ([None], [])
    assert net.outcomes()[-1] == "network:refused"


@pytest.mark.parametrize("approved", [frozenset(), frozenset({"shell"})])
async def test_a_card_approved_after_the_internet_was_taken_away_runs_nothing(
    tmp_path: Path, approved: frozenset[str]
) -> None:
    """Both the card for the network, and the one for the whole shell call."""
    net = _Net(tmp_path, approved=approved)
    net.on_card = lambda: setattr(net, "internet", "no")
    await net.gate.dispatch(_SHELL)
    assert len(net.questions) == 1
    assert NO_INTERNET in net.settled[-1].text
    assert "/w" not in net.runs


def test_network_card_question_shows_the_rules_always_would_save() -> None:
    assert network_card_question(
        _SHELL, "/w", saves=("shell: cd r", "shell: git push")
    ).endswith(
        "in /w? yes / always (only in the chat that asked; "
        "saves 'shell: cd r', 'shell: git push') / "
        "always everywhere / no (" + TAPBACK + ")"
    )


def test_every_card_lists_its_answers_in_the_typed_numbered_form() -> None:
    call = _call("t", item="A")
    full = card_question(call, 3)
    assert full.endswith(
        "? yes 3 / always 3 (only in the chat that asked) / "
        "always everywhere 3 / no 3 (" + TAPBACK + ")"
    )
    once = card_question(call, 3, once_only=True)
    assert "yes 3 / no 3" in once and "always 3" not in once and "❤️" in once
    saved = card_question(call, 3, saves='t(item="A")')
    assert saved.endswith(
        "? yes 3 / always 3 (only in the chat that asked; saves 't(item=\"A\")') / "
        "always everywhere 3 (saves 't(item=\"A\")') / no 3 (" + TAPBACK + ")"
    )
    assert "always" not in network_card_question(_SHELL, "/w", 3, saves=())
    scoped = network_card_question(_SHELL, "/w", 3, saves=("shell: git push",))
    assert scoped.endswith(
        "yes 3 / always 3 (only in the chat that asked; saves 'shell: git push') / "
        "always everywhere 3 / no 3 (" + TAPBACK + ")"
    )


class _Scoped:
    """A gate over tools ``t`` and ``p`` whose cards the test answers by hand."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        scope: dict[str, AlwaysScope],
        site: list[str | Exception] | None = None,
        answer: Approval = Approval.EVERYWHERE,
        parks: bool = True,
        moves_to: str | None = None,
        pre_tool: PreTool | None = None,
        approved: set[str] | None = None,
    ) -> None:
        """``moves_to`` is where the page goes while a blocking card is open."""
        self.ran: list[str] = []
        self.questions: list[str] = []
        self.promoted: list[str] = []
        self.held: list[tuple[int, Settle]] = []
        self.notices: list[str] = []
        self.holds = False
        self.site = site or ["site=a"]
        self._audit = tmp_path / "audit.jsonl"
        registry = ToolRegistry()

        for name in ("t", "p", "send_msg"):

            async def run(_name: str = name, **_: object) -> str:
                self.ran.append(_name)
                return "ok"

            registry.register(
                Tool(ToolSpec(name=name, description=".", parameters={}), run)
            )
        policy = GatePolicy(approved=approved or set(), always_scope=scope)

        def on_always(rule: str) -> None:
            self.promoted.append(rule)
            policy.allow_always(rule)

        async def ask(
            context: ToolContext, question: Callable[[int], str], call: str
        ) -> Approval:
            self.questions.append(question(1))
            if moves_to is not None:
                self.site[0] = moves_to
            return answer

        async def park(
            context: ToolContext,
            question: Callable[[int], str],
            settle: Settle,
            notice: str,
            call: str,
        ) -> Parked:
            number = len(self.questions) + 1
            self.questions.append(question(number))
            self.held.append((number, settle))
            self.notices.append(notice)
            return Parked(number, held=self.holds and bool(notice))

        hooks = HookRegistry()

        async def read(call: ToolCall, context: ToolContext) -> str:
            value = self.site[0]
            if isinstance(value, Exception):
                raise value
            return value

        hooks.register_scope("playwright", read)
        self.gate = GatedTools(
            registry=registry,
            policy=policy,
            audit=AuditLog(self._audit),
            context=CONTEXT,
            ask=ask,
            park=park if parks else None,
            on_always=on_always,
            pre_tool=pre_tool,
            scope=scope_reader(hooks, 1, logging.getLogger(__name__)),
        )

    async def settle(self, verdict: Approval = Approval.EVERYWHERE) -> Outcome:
        number, settle = self.held.pop(0)
        return await settle(number, Answer(verdict))

    def outcomes(self) -> list[str]:
        lines = self._audit.read_text().splitlines()
        return [json.loads(line)["outcome"] for line in lines]


_ITEM = {"t": AlwaysScope(args=("item",))}
_SITE = {"p": AlwaysScope(hook="playwright")}


async def test_always_on_an_arg_scoped_tool_covers_only_those_values(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope=_ITEM)
    await box.gate.dispatch(_call("t", item="A"))
    await box.settle()
    assert box.promoted == ['t(item="A")']
    assert "always everywhere 1 (saves 't(item=\"A\")')" in box.questions[0]
    assert await box.gate.dispatch(_call("t", item="A")) == "ok"
    assert box.outcomes()[-1] == 'rule:t(item="A")'
    assert await box.gate.dispatch(_call("t", item="B")) == pending_text(2)


async def test_a_two_argument_scope_matches_only_the_exact_pair(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope={"t": AlwaysScope(args=("item", "command"))})
    await box.gate.dispatch(_call("t", item="A", command="x"))
    await box.settle()
    assert await box.gate.dispatch(_call("t", item="A", command="x")) == "ok"
    await box.gate.dispatch(_call("t", item="A", command="y"))
    await box.gate.dispatch(_call("t", item="B", command="x"))
    assert len(box.questions) == 3


_TO_ONLY = {"send_msg": AlwaysScope(args=("to",))}


async def test_always_on_a_send_covers_only_the_recipients_it_named(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope=_TO_ONLY)
    await box.gate.dispatch(_call("send_msg", to="web:a"))
    await box.settle()
    assert box.promoted == ['send_msg(to="web:a")']
    assert await box.gate.dispatch(_call("send_msg", to="web:a")) == "ok"
    await box.gate.dispatch(_call("send_msg", to="web:a", cc=["web:b"]))
    assert len(box.questions) == 2


async def test_always_on_a_send_with_a_copy_saves_no_rule(tmp_path: Path) -> None:
    box = _Scoped(tmp_path, scope=_TO_ONLY)
    await box.gate.dispatch(_call("send_msg", to="web:a", bcc=["web:b"]))
    await box.settle()
    assert box.promoted == []
    await box.gate.dispatch(_call("send_msg", to="web:a", bcc=["web:b"]))
    assert len(box.questions) == 2 and box.ran == ["send_msg"]
    assert UNNAMED_COPY_NOTE in box.questions[0]
    assert NO_SCOPE_NOTE not in box.questions[0]


async def test_always_on_a_send_with_no_config_covers_only_its_recipients(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope={})
    await box.gate.dispatch(_call("send_msg", to="web:a"))
    await box.settle()
    assert box.promoted == ['send_msg(to="web:a", cc=null, bcc=null)']
    assert await box.gate.dispatch(_call("send_msg", to="web:a")) == "ok"
    await box.gate.dispatch(_call("send_msg", to="web:a", cc=["web:b"]))
    await box.gate.dispatch(_call("send_msg", to="web:a", bcc=["web:b"]))
    assert len(box.questions) == 3


async def test_the_card_names_who_an_always_on_a_send_covers(tmp_path: Path) -> None:
    box = _Scoped(tmp_path, scope={})
    await box.gate.dispatch(_call("send_msg", to="web:a", cc=["web:b"]))
    question = box.questions[0]
    assert "always 1 (only in the chat that asked; only sends to web:a, cc web:b)" in (
        question
    )
    assert "always everywhere 1 (only sends to web:a, cc web:b)" in question
    note = card_question(
        _call("send_msg", to="web:a", cc=["web:b"]),
        covers="only sends to web:a, cc web:b",
        saves='send_msg(to="web:a", cc=["web:b"], bcc=null)',
    ).parts["note"]
    assert note == "Either always answer will cover only sends to web:a, cc web:b."


async def test_a_plain_send_msg_rule_still_approves_sends(tmp_path: Path) -> None:
    for approved in ({"send_msg"}, {"*"}):
        box = _Scoped(tmp_path, scope={}, approved=approved)
        assert await box.gate.dispatch(_call("send_msg", to="web:a", cc=["web:b"])) == (
            "ok"
        )
        assert box.questions == []


async def test_a_configured_send_scope_still_asks_over_a_plain_send_rule(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope=_TO_ONLY, approved={"send_msg"})
    await box.gate.dispatch(_call("send_msg", to="web:a"))
    assert box.ran == [] and len(box.questions) == 1


async def test_a_hook_scoped_rule_follows_the_hooks_value(tmp_path: Path) -> None:
    box = _Scoped(tmp_path, scope=_SITE)
    await box.gate.dispatch(_call("p"))
    await box.settle()
    assert box.promoted == ["p(site=a)"]
    assert await box.gate.dispatch(_call("p")) == "ok"
    box.site[0] = "site=b"
    assert await box.gate.dispatch(_call("p")) == pending_text(2)


async def test_a_scope_that_moved_under_a_parked_card_raises_a_new_one(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope=_SITE)
    await box.gate.dispatch(_call("p"))
    box.site[0] = "site=b"
    told = await box.settle()
    assert told == scope_changed(1, _call("p"), pending_text(2))
    assert box.ran == [] and box.promoted == []
    assert "p(site=b)" in box.questions[1]
    assert "scope:changed" in box.outcomes()
    await box.settle()
    assert box.ran == ["p"] and box.promoted == ["p(site=b)"]


async def test_a_card_raised_again_for_a_moved_scope_keeps_its_reason(
    tmp_path: Path,
) -> None:
    decider = fixed_decider(Verdict.ASK, reason="leaks data")
    box = _Scoped(tmp_path, scope=_SITE, pre_tool=decider)
    await box.gate.dispatch(_call("p"))
    box.site[0] = "site=b"
    told = await box.settle()
    assert told == scope_changed(1, _call("p"), pending_text(2, "leaks data"))
    assert box.questions[1].endswith("why: leaks data")


async def test_a_scope_that_moved_under_a_blocking_card_cards_again(
    tmp_path: Path,
) -> None:
    box = _Scoped(
        tmp_path, scope=_SITE, parks=False, answer=Approval.ONCE, moves_to="site=b"
    )
    assert await box.gate.dispatch(_call("p")) == "ok"
    assert len(box.questions) == 2 and box.ran == ["p"]


async def test_a_failing_scope_hook_cards_and_always_saves_nothing(
    tmp_path: Path,
) -> None:
    box = _Scoped(tmp_path, scope=_SITE, site=[RuntimeError("no page")])
    await box.gate.dispatch(_call("p"))
    assert NO_SCOPE_NOTE in box.questions[0]
    await box.settle()
    assert box.ran == ["p"] and box.promoted == []


def _network_net(tmp_path: Path, command: str, **kwargs: object) -> _Net:
    net = _Net(tmp_path, Approval.EVERYWHERE, **kwargs)  # type: ignore[arg-type]
    net.command = ToolCall(id="1", name="shell", arguments={"command": command})
    return net


async def test_always_on_a_network_card_saves_a_rule_per_part(
    tmp_path: Path,
) -> None:
    net = _network_net(tmp_path, "git push origin x")
    await net.gate.dispatch(net.command)
    assert net.promoted == ["shell: git push"]
    assert (
        "always 1 (only in the chat that asked; saves 'shell: git push')"
        in net.questions[0]
    )
    again = _call("shell", command="git push origin y")
    assert await net.gate.dispatch(again) == "net:/w"
    assert len(net.questions) == 1
    assert net.outcomes()[-1] == "network:rule"


async def test_one_unsaved_part_cards_the_whole_command(tmp_path: Path) -> None:
    net = _network_net(tmp_path, "git push origin x")
    await net.gate.dispatch(net.command)
    await net.gate.dispatch(_call("shell", command="git push x; curl https://y"))
    assert len(net.questions) == 2


async def test_a_substitution_reaches_the_hooks_and_saves_nothing(
    tmp_path: Path,
) -> None:
    seen: list[str] = []
    net = _network_net(tmp_path, "git push $(x)", pre_tool=fixed_decider(None, seen))
    await net.gate.dispatch(net.command)
    assert seen and net.promoted == []
    assert net.questions == [network_card_question(net.command, "/w", 1)]


async def test_a_tripped_check_may_be_held_and_its_member_told_so(
    tmp_path: Path,
) -> None:
    decider = fixed_decider(Verdict.ASK, reason="leaks data")
    box = _Scoped(tmp_path, scope={}, pre_tool=decider)
    box.holds = True
    call = _call("t", item="x")
    assert await box.gate.dispatch(call) == held_text(1, "leaks data")
    assert box.notices == [held_notice(call, "leaks data")]
    assert box.ran == []
    assert (await box.settle(Approval.ONCE)).verdict == "approved"
    assert box.ran == ["t"]
    assert box.outcomes() == [
        "hook:auto:ask+card:pending",
        "hook:auto:ask+card:held",
        "hook:auto:ask+card:once",
    ]


async def test_a_card_that_always_needs_the_owner_is_never_held(tmp_path: Path) -> None:
    abstains = _Scoped(tmp_path, scope={}, pre_tool=fixed_decider(None))
    abstains.holds = True
    assert await abstains.gate.dispatch(_call("t")) == pending_text(1)
    assert abstains.notices == [""]

    seen: list[str] = []

    async def park(
        context: ToolContext,
        question: Callable[[int], str],
        settle: Settle,
        notice: str,
        call: str,
    ) -> Parked:
        seen.append(notice)
        return Parked(1, held=False)

    gated, _ = make_gated(
        tmp_path,
        Approval.ONCE,
        park=park,
        rules=CoreRules(always_ask=frozenset({"gray"})),
        pre_tool=fixed_decider(Verdict.ASK, reason="leaks data"),
    )
    await gated.dispatch(_call("gray"))
    assert seen == [""]


async def test_a_card_raised_again_after_the_owner_approved_is_not_held(
    tmp_path: Path,
) -> None:
    decider = fixed_decider(Verdict.ASK, reason="leaks data")
    box = _Scoped(tmp_path, scope=_SITE, pre_tool=decider)
    box.holds = True
    await box.gate.dispatch(_call("p"))
    box.site[0] = "site=b"
    told = await box.settle()
    assert told == scope_changed(1, _call("p"), pending_text(2, "leaks data"))
    assert box.notices[1] == ""
