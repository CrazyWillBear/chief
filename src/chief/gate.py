"""The tool gate: thin, code-enforced safety.

NEVER and APPROVED lists decide most calls; read-only tools auto-approve; a
package's ``pre_tool`` hook may then decide what is left, before the approved
list (``chief.hooks.pretool``); the remaining gray zone raises an approval card
(where it lands: ``gate_surface``). With a parker (web threads) a carded call
returns at once; it runs when the owner approves, and its outcome reaches the
thread as a new message. Without one the call blocks for the answer. From a
card the owner can approve once or "always allow" a tool, which persists it to
the approved set (#187). Every call that does *not* raise a card is instead
announced on the session's surface as it starts (on an iMessage thread only a refusal:
``gate_surface``), so an approved or "always" tool stays visible to the owner
instead of running silently.

The ``shell`` tool's calls have no network. One that needs it comes back as
``NeedsNetwork`` and is gated again, by the hooks and then a card, whatever the
approved list says; a card the owner already approved for that call covers it.

Everything behavioral lives in prompts — this file only enforces.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial

from chief.approvals import Approval, Resolution, Settled
from chief.audit import AuditLog
from chief.gate_policy import CORE_APPROVED, Decision, GatePolicy
from chief.gate_text import (
    announce_text,
    card_denied,
    card_question,
    hook_denied,
    network_card_question,
    never_denied,
    pending_approved,
    pending_denied,
    pending_expired,
    pending_text,
)
from chief.hooks.posttool import PostTool
from chief.hooks.pretool import PreTool, Verdict
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import NeedsNetwork, ToolContext, ToolDispatcher

logger = logging.getLogger(__name__)


AskApproval = Callable[[ToolContext, str], Awaitable[Approval]]
# Finishes a parked call once its card closes; the text to wake the thread with.
Settle = Callable[[int, Resolution], Awaitable[str | None]]
# Parks a card (context, question by card number, settle); returns its number.
ParkApproval = Callable[[ToolContext, Callable[[int], str], Settle], Awaitable[int]]
AllowAlways = Callable[[str], None]
Announce = Callable[[ToolContext, str], Awaitable[None]]


class GatedTools:
    """Per-session tool dispatcher: gate + audit around the shared registry."""

    def __init__(
        self,
        *,
        registry: ToolDispatcher,
        policy: GatePolicy,
        audit: AuditLog,
        context: ToolContext,
        ask: AskApproval,
        park: ParkApproval | None = None,
        on_always: AllowAlways | None = None,
        announce: Announce | None = None,
        pre_tool: PreTool | None = None,
        post_tool: PostTool | None = None,
    ) -> None:
        """Wrap a shared registry for one session.

        Args:
            registry: The tool dispatcher the gate guards.
            policy: The never/approved lists.
            audit: Log every call is recorded in.
            context: The session's thread, channel and subagent identity.
            ask: Raises an approval card and blocks for the answer.
            park: Raises a card without waiting; None blocks on ``ask``. Only
                for a thread typed text can't answer: there an open card would
                consume every later owner message.
            on_always: Called with the tool name on an "always allow" answer.
            announce: Tells the owner's surface a call is starting; None is silent.
            pre_tool: Asks the packages' pre_tool hooks; None skips the seam.
            post_tool: Screens the result of a call that ran after its card,
                outside the turn loop that screens the rest.
        """
        self._registry = registry
        self._policy = policy
        self._audit = audit
        self._context = context
        self._ask = ask
        self._park = park
        self._on_always = on_always or (lambda _name: None)
        self._announce = announce
        self._pre_tool = pre_tool
        self._post_tool = post_tool

    def specs(self) -> list[ToolSpec]:
        """List the underlying registry's tool specs.

        Returns:
            The specs of every registered tool.
        """
        return self._registry.specs()

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Gate one tool call, then run it if allowed or card it.

        Args:
            call: The tool call the model made.
            context: Ignored; the session's own context is always used.

        Returns:
            The tool's result, an error string for an unknown or denied tool, or
            the pending notice for a parked one.
        """
        if call.name not in {spec.name for spec in self._registry.specs()}:
            # A hallucinated tool name must never interrupt the owner with an
            # approval card (or worse, persist an "always" for a name that
            # doesn't exist) — fail straight back to the model so it can
            # self-correct. Nothing runs, so nothing is announced either.
            self._record(call, "unknown_tool")
            return await self._registry.dispatch(call, self._context)
        decision = self._policy.decide(call.name)
        read_only = call.name in self._read_only()
        hooked = None
        if not (decision is Decision.NEVER or read_only or call.name in CORE_APPROVED):
            hooked = await self._ask_hooks(call)
        if hooked is not None and hooked[1] is not Verdict.ASK:
            package, verdict = hooked
            self._record(call, f"hook:{package}:{verdict.value}")
            denied = verdict is Verdict.DENY
            await self._announce_call(call, denied=denied, by=package)
            if denied:
                return hook_denied(call.name, package)
            return await self._run(call)
        if hooked is not None:  # a hook asked: card, even for an approved tool
            return await self._card(call, via=hooked[0])
        if decision is Decision.ASK and read_only:
            self._record(call, "read_only")
            await self._announce_call(call, denied=False)
        elif decision is Decision.ASK:
            # The card already shows the call; a second line would double it.
            return await self._card(call)
        else:
            self._record(call, f"list:{decision.value}")
            await self._announce_call(call, denied=decision is Decision.NEVER)
            if decision is Decision.NEVER:
                return never_denied(call.name)
        return await self._run(call)

    async def _run(self, call: ToolCall, *, owner: bool = False) -> str:
        """Run a cleared call; one that turns out to need network is gated for it.

        ``owner`` says the owner approved this very call on its card, which
        covers the network too.
        """
        result = await self._registry.dispatch(call, self._context)
        if not isinstance(result, NeedsNetwork):
            return result
        if owner:
            self._record(call, "network:owner-card")
            return await self._run_networked(call, result.cwd)
        return await self._gate_network(call, result.cwd)

    async def _run_networked(self, call: ToolCall, cwd: str) -> str:
        """Run a call with network, in the directory it was made in."""
        context = replace(self._context, network_cwd=cwd)
        return await self._registry.dispatch(call, context)

    async def _gate_network(self, call: ToolCall, cwd: str) -> str:
        """Decide a network grant: the hooks, else a card; never the lists."""
        hooked = await self._ask_hooks(call)
        if hooked is not None and hooked[1] is not Verdict.ASK:
            package, verdict = hooked
            self._record(call, f"network:hook:{package}:{verdict.value}")
            denied = verdict is Verdict.DENY
            await self._announce_call(call, denied=denied, by=package)
            if denied:
                return hook_denied(call.name, package)
            return await self._run_networked(call, cwd)
        return await self._card(call, via=hooked[0] if hooked else None, network=cwd)

    async def _ask_hooks(self, call: ToolCall) -> tuple[str, Verdict] | None:
        """Ask the pre_tool hooks; None when there are none or all abstain."""
        if self._pre_tool is None:
            return None
        return await self._pre_tool(call, self._context)

    async def _announce_call(
        self, call: ToolCall, *, denied: bool, by: str | None = None
    ) -> None:
        """Tell the owner's channel a call is starting (best effort)."""
        if self._announce is None:
            return
        # Sent before the tool runs: the point is visibility into work in flight.
        # A dead channel must never break the call, so failures are swallowed.
        try:
            text = announce_text(call, denied=denied, by=by)
            await self._announce(self._context, text)
        except Exception:
            logger.exception("failed to announce tool call %s", call.name)

    async def _card(
        self, call: ToolCall, via: str | None = None, network: str | None = None
    ) -> str:
        """Card the call: park it (``_settle`` finishes it), or block on it.

        ``network`` is the directory of a call carded for a network grant; an
        "always" answer to that card counts as once.
        """
        question = (
            partial(card_question, call)
            if network is None
            else partial(network_card_question, call, network)
        )
        if self._park is None:
            answer = await self._ask(self._context, question())
            self._record_card(call, via, answer.value, network)
            if answer is Approval.DENY:
                return card_denied(call.name)
            # Unscreened here: the turn loop screens what a call returns.
            if network is not None:
                return await self._run_networked(call, network)
            if answer is Approval.ALWAYS:
                self._on_always(call.name)
            return await self._run(call, owner=True)
        self._record_card(call, via, "pending", network)
        card_id = await self._park(
            self._context, question, partial(self._settle, call, via, network)
        )
        return pending_text(card_id)

    async def _settle(
        self,
        call: ToolCall,
        via: str | None,
        network: str | None,
        card_id: int,
        resolution: Resolution,
    ) -> str | None:
        """Finish a parked call: the message to wake its thread with, if any."""
        if isinstance(resolution, Settled):
            self._record_card(call, via, resolution.value, network)
            if resolution is Settled.WITHDRAWN:
                return None  # chief withdrew it itself; nothing to tell
            return pending_expired(card_id, call.name)
        self._record_card(call, via, resolution.verdict.value, network)
        if resolution.verdict is Approval.DENY:
            return pending_denied(card_id, call.name, resolution.reason)
        if network is not None:
            result = await self._run_networked(call, network)
        else:
            if resolution.verdict is Approval.ALWAYS:
                self._on_always(call.name)
            result = await self._run(call, owner=True)
        if self._post_tool is not None:
            result = await self._post_tool(call, result)
        return pending_approved(card_id, call.name, result)

    def _record_card(
        self, call: ToolCall, via: str | None, state: str, network: str | None
    ) -> None:
        scope = "" if network is None else "network:"
        hook = f"hook:{via}:ask+" if via else ""
        self._record(call, f"{scope}{hook}card:{state}")

    def _read_only(self) -> set[str]:
        return {spec.name for spec in self._registry.specs() if spec.read_only}

    def _record(self, call: ToolCall, outcome: str) -> None:
        # A subagent's calls carry its parent's thread plus its own run id.
        extra = {"subagent": self._context.subagent} if self._context.subagent else {}
        self._audit.record(
            "tool_call",
            tool=call.name,
            arguments=call.arguments,
            outcome=outcome,
            thread=self._context.thread_key,
            channel=self._context.channel,
            **extra,
        )
