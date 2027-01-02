"""The tool gate: thin, code-enforced safety.

``gate.never`` denies, ahead of everything, and a call that could never succeed
(a ``send_msg`` the router would refuse) is refused with no card. An owner-only
call (``gate_rules``) raises a card no hook can skip, where "always" counts as once.
What core allows outright, approved tools, read-only tools and calls a saved scoped
rule matches run with no hook. Only the rest reaches the packages' ``pre_tool``
hooks, and raises a card (``gate_surface``) if none decides it. A hook can refuse a
send from a chat with other people to the owner's chats, never allow it. A
parked card (web and iMessage threads) returns at once and its outcome arrives later;
without a parker the call blocks for the answer.

"Always" saves a rule (``gate_policy``). A tool scoped by a package's ``scope``
hook has its value read again after the card: if it moved, the call does not
run and a new card is raised.

The ``shell`` tool's calls have no network. One that needs it comes back as
``NeedsNetwork`` and is gated again. A saved ``shell:`` rule for every part of
the command grants it; otherwise the hooks and then a card decide, whatever the
tool's name on the approved list says. A card the owner already approved for
that call covers it.

Everything behavioral lives in prompts — this file only enforces.
"""

import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from chief.audit import AuditLog
from chief.gate_cards import (
    AllowAlways,
    AskApproval,
    Carded,
    CardFlow,
    ParkApproval,
    ReadStored,
    Settle,
)
from chief.gate_policy import (
    ASK_HERE,
    SHELL_PREFIX,
    Decision,
    GatePolicy,
    folder_rule,
    recipient_rules,
    says_apps,
    shell_rule_matches,
    shell_words_unreadable,
)
from chief.gate_text import (
    NO_INTERNET,
    announce_text,
    hook_denied,
    never_denied,
    outside_text,
    unusable_text,
)
from chief.hooks.posttool import PostTool
from chief.hooks.pretool import PreTool, Ruling, Verdict
from chief.hooks.scope import ScopeReader
from chief.permissions import Internet
from chief.persistence.session_files import SessionFiles
from chief.persistence.session_settings import RuleList
from chief.provider.base import ToolCall, ToolSpec
from chief.recipients import REPLY
from chief.tools import NeedsNetwork, ToolContext, ToolDispatcher

logger = logging.getLogger(__name__)

TO_OWNERS_CHAT = (
    "Other people are in this chat, so its messages to your own chats always ask."
)
# The tools that send words out of a chat.
_SENDS = ("send_msg", REPLY)

Announce = Callable[[ToolContext, str], Awaitable[None]]
# Says core allows a call no hook need see, where that takes more than the call.
Outright = Callable[[ToolCall, ToolContext], Awaitable[bool]]
# How a send from a chat with other people to the owner's chats is decided: "ask"
# whatever a hook says, "on" without a card unless a hook refuses it, or None when it is
# no such send.
OwnerSend = Callable[[ToolCall, ToolContext], Awaitable[Literal["ask", "on"] | None]]
# Says why a call can't succeed, whoever approves it; None when it may.
Refusal = Callable[[ToolCall, ToolContext], Awaitable[str | None]]


@dataclass(frozen=True)
class OwnerCard:
    """The owner's card core names for a call: its rule and what it tells the owner.

    Attributes:
        rule: The rule the card is recorded under.
        reason: Why the owner is asked, shown on the card; empty for none.
        schedules: The identities of the schedules the reason names, in id order.
        shown: What the card shows beside the call's arguments; the chat that
            called is not told.
        granted: The tools beyond its chat's that the approved call may hand on.
        replaces: The text the card showed as what the call replaces; the approved
            call writes only over that.
        always: The rule an "always" answer saves; None counts it as once. The
            rule that names the card is what reads it.
        covers: What that rule covers, in words.
        answered: Called once the owner answers the card, yes or no.
    """

    rule: str
    reason: str = ""
    schedules: tuple[str, ...] = ()
    shown: Mapping[str, object] = field(default_factory=dict)
    granted: tuple[str, ...] = ()
    replaces: str | None = None
    always: str | None = None
    covers: str = ""
    answered: Callable[[], None] | None = None


# The card a call needs, or None; a card it names is never skipped.
OwnerRule = Callable[[ToolCall, ToolContext], Awaitable[OwnerCard | None]]
# Whether this chat's commands get the internet, asked at each one that needs it.
InternetNow = Callable[[], Internet]
# Names why a call's card, if a pre_tool hook asks for one, is once-only; None for none.
LeadRule = Callable[[ToolCall, ToolContext], Awaitable[str | None]]
# Names the file a call writes outside its chat's own folders, if other people write
# in the chat.
Outside = Callable[[ToolCall, ToolContext], Awaitable[Path | None]]
# Why a card is once-only: the folder "always" would name isn't there yet.
OUTSIDE = "outside"
# Adds to a call what it would send but does not name, so the card and judge show it.
Reveal = Callable[[ToolCall, ToolContext], Awaitable[ToolCall]]

__all__ = [
    "Announce",
    "AskApproval",
    "GatedTools",
    "ParkApproval",
    "OwnerCard",
    "Settle",
]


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
        scope: ScopeReader | None = None,
        outright: Outright | None = None,
        refusal: Refusal | None = None,
        owner_rule: OwnerRule | None = None,
        stored: ReadStored | None = None,
        lead_rule: LeadRule | None = None,
        reveal: Reveal | None = None,
        here: SessionFiles | None = None,
        others: bool = False,
        owner_send: OwnerSend | None = None,
        internet: InternetNow = lambda: "ask",
        outside: Outside | None = None,
    ) -> None:
        """Wrap a shared registry for one session.

        Args:
            registry: The tool dispatcher the gate guards.
            policy: The never/approved rules and tool scopes.
            audit: Log every call is recorded in.
            context: The session's thread, channel and subagent identity.
            ask: Raises an approval card and blocks for the answer.
            park: Raises a card without waiting; None blocks on ``ask``. Only
                for a thread typed text can't answer: there an open card would
                consume every later owner message.
            on_always: Called with each rule an "always allow" answer saves.
            announce: Tells the owner's surface a call is starting; None is silent.
            pre_tool: Asks the packages' pre_tool hooks; None skips the seam.
            post_tool: Screens the result of a call that ran after its card,
                outside the turn loop that screens the rest.
            scope: Reads a package's scope hook; None reads no value.
            outright: Allows more calls outright than the core rules, which see
                only the call; None allows no more.
            refusal: Says why a call is refused before any card or hook; None
                refuses none.
            owner_rule: Names a call that always needs the owner's card, as an
                owner-only call does; None names none.
            stored: Reads what the stored row a call moves holds, for any card it gets.
            lead_rule: Names a call whose hook-asked card counts "always" as
                once and saves nothing; None names none.
            reveal: Adds to a call the text it would send, shown on its card and
                to its judge; None adds none.
            here: The session store whose ``allow`` and ``ask`` rules apply to
                this chat; None means the chat has none.
            others: Whether the chat reaches other people: a send there skips no
                card on a broad rule, and "always" saves to this chat alone.
            owner_send: Decides a send from such a chat to the owner's chats; None
                leaves it to the hooks.
            internet: Whether the chat's shell commands get the internet now.
            outside: Names the file a call writes outside the chat's own folders,
                where other people write; None names none.
        """
        self._registry = registry
        self._policy = policy
        self._audit = audit
        self._context = context
        self._announce = announce
        self._pre_tool = pre_tool
        self._scope = scope
        self._outright = outright
        self._refusal = refusal
        self._owner_rule = owner_rule
        self._lead_rule = lead_rule
        self._reveal = reveal
        self._here = here
        self._others = others
        self._owner_send = owner_send
        self._internet = internet
        self._outside = outside
        self._cards = CardFlow(
            here_only=others,
            policy=policy,
            context=context,
            ask=ask,
            park=park,
            on_always=on_always or (lambda _rule: None),
            post_tool=post_tool,
            record=self._record,
            run=self._run_carded,
            run_networked=self._run_granted,
            scope_value=self._scope_value,
            named=self._named,
            stored=stored,
            here=here,
        )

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
            # A hallucinated tool name must never card the owner (or persist
            # an "always" for a name that doesn't exist): fail straight back to
            # the model to self-correct. Nothing runs, so nothing is announced.
            self._record(call, "unknown_tool")
            return await self._registry.dispatch(call, self._context)
        decision = self._policy.decide(call.name)
        if decision is Decision.NEVER:
            self._record(call, "list:never")
            await self._announce_call(call, denied=True)
            return never_denied(call.name)
        if self._refusal is not None and (
            problem := await self._refusal(call, self._context)
        ):
            self._record(call, "core:refused")
            return f"error: {problem}"
        rules = self._policy.rules
        call = rules.pin(call)  # judged, carded and recorded as what gets written
        if self._reveal is not None:
            call = await self._reveal(call, self._context)
        # Before the other owner-only rules, whose cards give no reason.
        if named := await self._named(call):
            return await self._cards.raise_card(named)
        if rule := rules.owner_only(call):
            return await self._cards.raise_card(Carded(call, rule=rule))
        if reason := self._blocked_here():
            return await self._cards.raise_card(
                Carded(call, rule=ASK_HERE, reason=unusable_text(reason))
            )
        scope = await self._scope_value(call)
        rule = self._policy.rule_for(call, scope)
        # An "ask" rule for this chat cards the call even when the lists approve it.
        if reason := self._asked_here(call, rule):
            carded = Carded(call, scope=scope, reason=reason, rule=ASK_HERE)
            return await self._cards.raise_card(carded)
        if self._outside is not None and (
            target := await self._outside(call, self._context)
        ):
            return await self._gate_outside(call, target)
        # A lead message is judged by the hooks first; outright only clears it
        # once they stay silent. Any other call is cleared before them.
        lead = await self._lead_rule(call, self._context) if self._lead_rule else None
        judged = lead is not None
        # With other people, only an "always" for this chat, or for the very
        # recipients of a send_msg, skips a send's card.
        broad = not (self._others and call.name in _SENDS)
        if broad and (
            rules.allowed_outright(call)
            or (lead is None and await self._is_outright(call))
        ):
            return await self._clear(call, "core:allow")
        if broad and decision is Decision.APPROVED:
            return await self._clear(call, "list:approved")
        if call.name in self._read_only():
            return await self._clear(call, "read_only")
        if saved := self._policy.saved_rule(call, scope):
            return await self._clear(call, f"rule:{saved}")
        # A judged (lead) call never skips the hooks on an "allow" rule of this chat;
        # once they abstain, that rule clears it.
        if not judged and self._here_allows(rule):
            return await self._clear(call, f"here:{rule}")
        to_owner = (
            await self._owner_send(call, self._context) if self._owner_send else None
        )
        hooked = await self._ask_hooks(call)
        # The owner's On answers any question of a hook's, but not its refusal.
        if to_owner == "on" and (
            hooked is None or hooked[1].verdict is not Verdict.DENY
        ):
            return await self._clear(call, "here:on")
        if to_owner and (hooked is None or hooked[1].verdict is Verdict.ALLOW):
            return await self._cards.raise_card(
                Carded(call, scope=scope, reason=TO_OWNERS_CHAT)
            )
        if hooked is None:
            if judged and broad and await self._is_outright(call):
                return await self._clear(call, "core:allow")
            if self._here_allows(rule):
                return await self._clear(call, f"here:{rule}")
            # "Always" for a lead's call with no scope would cover every later one,
            # whoever it reaches, so it counts as once.
            unscoped = self._policy.scope_for(call.name) is None
            carded = Carded(call, scope=scope, rule=lead if unscoped else None)
            # The card already shows the call; a second line would double it.
            return await self._cards.raise_card(carded)
        package, ruling = hooked
        verdict = ruling.verdict
        if verdict is Verdict.ASK:
            carded = Carded(
                call, via=package, scope=scope, reason=ruling.reason, rule=lead
            )
            return await self._cards.raise_card(carded)
        self._record(call, f"hook:{package}:{verdict.value}")
        denied = verdict is Verdict.DENY
        await self._announce_call(call, denied=denied, by=package)
        if denied:
            return hook_denied(call.name, package, ruling.reason)
        return await self._run(call)

    async def _named(self, call: ToolCall) -> Carded | None:
        """The card the owner rule names for a call, as things are now."""
        if self._owner_rule is None:
            return None
        card = await self._owner_rule(call, self._context)
        if card is None:
            return None
        return Carded(
            call,
            rule=card.rule,
            reason=card.reason,
            schedules=card.schedules,
            shown=card.shown,
            granted=card.granted,
            replaces=card.replaces,
            always=card.always,
            covers=card.covers,
            answered=card.answered,
        )

    async def _gate_outside(self, call: ToolCall, target: Path) -> str:
        """Card a write outside the chat's own folders, where other people write.

        Only this chat's own rule for that very folder clears it.
        """
        rule = folder_rule(target.parent)
        if self._here_allows(rule):
            return await self._clear(call, f"here:{rule}")
        # "Always" needs a folder that is there: one made later may be a link.
        once = None if os.path.isdir(target.parent) else OUTSIDE
        return await self._cards.raise_card(
            Carded(call, folder=target.parent, rule=once, reason=outside_text(target))
        )

    def _here_allows(self, rule: str | None) -> bool:
        """Whether this chat's "allow" rules name ``rule``."""
        return rule is not None and rule in self._here_rules("allow")

    async def _run_by_rule(self, call: ToolCall, cwd: str, *, apps: bool) -> str:
        """Run a networked call that a saved rule grants, without a card."""
        self._record(call, "network:rule")
        await self._announce_call(call, denied=False)
        return await self._run_granted(call, cwd, apps=apps)

    def _blocked_here(self) -> str | None:
        """Why every call in this chat asks, when its settings cannot be used."""
        if self._here is None:
            return None
        return self._here.blocked(self._context.thread_key)

    def _here_rules(self, which: RuleList) -> frozenset[str]:
        """This chat's ``allow`` or ``ask`` rules; none without a session store."""
        if self._here is None:
            return frozenset()
        return frozenset(self._here.rules(self._context.thread_key, which))

    def _asked_here(self, call: ToolCall, rule: str | None) -> str | None:
        """Why this chat's "ask" rules card the call, if they do.

        A send is named by each recipient's rule, so a rule for one recipient
        cards any send that copies it. A scoped call whose value can't be read
        has no rule to name, so any of its "ask" rules cards it.
        """
        asked = self._here_rules("ask")
        names = (call.name, rule, *recipient_rules(call))
        if name := next((n for n in names if n and n in asked), None):
            return f"This chat always asks for {name}."
        entry = self._policy.always_scope.get(call.name)
        if (
            rule is None
            and entry is not None
            and entry.hook
            and any(a.startswith(f"{call.name}(") for a in asked)
        ):
            return (
                f"This chat asks for {call.name}(…), and this call's value can't "
                "be read, so none can be checked."
            )
        return None

    async def _is_outright(self, call: ToolCall) -> bool:
        """Whether the app's outright rule clears this call without a card."""
        return self._outright is not None and await self._outright(call, self._context)

    async def _clear(self, call: ToolCall, outcome: str) -> str:
        """Run a call that needs no card: record it, announce it, run it."""
        self._record(call, outcome)
        await self._announce_call(call, denied=False)
        return await self._run(call)

    async def _run(self, call: ToolCall) -> str:
        """Run a cleared call; one that turns out to need network is gated for it."""
        result = await self._registry.dispatch(call, self._context)
        if isinstance(result, NeedsNetwork):
            return await self._gate_network(call, result)
        return result

    async def _run_carded(self, carded: Carded) -> str:
        """Run the very call the owner approved on its card.

        That covers the network too, and other apps if the command shows it
        (``says_apps``), but no schedule the card did not name, no row that
        no longer holds what the card showed, and no tool beyond the chat's that
        it did not list.
        """
        call = carded.call
        context = replace(
            self._context,
            schedules=carded.schedules,
            stored=carded.stored,
            granted=carded.granted,
            replaces=carded.replaces,
        )
        result = await self._registry.dispatch(call, context)
        if not isinstance(result, NeedsNetwork):
            return result
        if not result.apps or says_apps(call.arguments.get("command", "")):
            self._record(call, "network:owner-card")
            return await self._run_granted(call, result.cwd, apps=result.apps)
        return await self._gate_network(call, result)

    async def _run_granted(self, call: ToolCall, cwd: str, *, apps: bool) -> str:
        """Run a call with network, in the directory it was made in.

        ``apps`` lets it make other apps act too; a call that turns out to want that
        without it is decided anew. A chat that lost the internet gets neither,
        whoever approved the call before.
        """
        if self._internet() == "no":
            self._record(call, "network:refused")
            return NO_INTERNET
        context = replace(self._context, network_cwd=cwd, apps=apps)
        result = await self._registry.dispatch(call, context)
        if isinstance(result, NeedsNetwork) and not apps:
            return await self._gate_network(call, result)
        return result

    async def _gate_network(self, call: ToolCall, needs: NeedsNetwork) -> str:
        """Decide a network grant.

        In this order: the chat's permission to take it away, its "ask" rules, saved
        rules, its permission to give it, the hooks, a card.
        """
        if self._internet() == "no":
            self._record(call, "network:refused")
            return f"{needs}\n\n{NO_INTERNET}"
        cwd, apps = needs.cwd, needs.apps
        command = call.arguments.get("command", "")
        if reason := self._asked_shell(command):
            carded = Carded(call, network=cwd, apps=apps, reason=reason, rule=ASK_HERE)
            return await self._cards.raise_card(carded)
        here = self._here_rules("allow")
        if self._policy.shell_allowed(command, here, apps=apps):
            return await self._run_by_rule(call, cwd, apps=apps)
        if self._internet() == "yes" and not apps:
            self._record(call, "network:permission")
            return await self._run_granted(call, cwd, apps=False)
        # The hooks see the call alone, so not that it is about apps.
        unseen = apps and not says_apps(command)
        hooked = None if unseen else await self._ask_hooks(call)
        package, ruling = hooked or (None, Ruling(Verdict.ASK))
        verdict = ruling.verdict
        if package is not None and verdict is not Verdict.ASK:
            self._record(call, f"network:hook:{package}:{verdict.value}")
            denied = verdict is Verdict.DENY
            await self._announce_call(call, denied=denied, by=package)
            if denied:
                return hook_denied(call.name, package, ruling.reason)
            return await self._run_granted(call, cwd, apps=apps)
        carded = Carded(call, via=package, network=cwd, apps=apps, reason=ruling.reason)
        return await self._cards.raise_card(carded)

    def _asked_shell(self, command: str) -> str | None:
        """Why this chat's "ask" shell rules card a command for the network, if so.

        A command that can't be read has no words to match, so any shell "ask" rule
        cards it: the card cannot be skipped by a hook either. Otherwise a rule
        cards the command when its words appear in it, in order.
        """
        rules = sorted(a for a in self._here_rules("ask") if a.startswith(SHELL_PREFIX))
        if not rules:
            return None
        if self._policy.shell_rules(command) is None or shell_words_unreadable(command):
            return (
                "This chat asks for shell: rules, and this command can't be "
                "read, so none can be checked."
            )
        if part := next((r for r in rules if shell_rule_matches(r, command)), None):
            return f"This chat always asks for {part}."
        return None

    async def _scope_value(self, call: ToolCall) -> str | None:
        """Read a hook-scoped tool's value; None for any other or a failure."""
        entry = self._policy.always_scope.get(call.name)
        if entry is None or not entry.hook or self._scope is None:
            return None
        return await self._scope(entry.hook, call, self._context)

    async def _ask_hooks(self, call: ToolCall) -> tuple[str, Ruling] | None:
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
