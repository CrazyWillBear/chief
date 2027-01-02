"""The life of one approval card: raise it, then finish the call it answers.

``gate.py`` decides which calls are carded. Here the card's question is built,
it is parked or blocked on, and an approved call runs: "always" saving its
rules first, and a hook-scoped call whose value moved carded again instead.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import NamedTuple, Protocol

from chief.approvals import Approval, Resolution, Settled
from chief.gate_held import held_notice, held_text
from chief.gate_outcomes import (
    Outcome,
    pending_approved,
    pending_denied,
    pending_expired,
    pending_reloaded,
    pending_withdrawn,
    scope_changed,
)
from chief.gate_policy import GatePolicy, folder_rule, send_words
from chief.gate_text import (
    RULE_UNSAVED,
    card_denied,
    card_question,
    folder_words,
    leader_call_text,
    network_card_question,
    pending_text,
)
from chief.hooks.posttool import PostTool
from chief.persistence.session_files import SessionFiles
from chief.provider.base import ToolCall
from chief.recipients import REPLY, recipients_of
from chief.tools import SentText, ToolContext

# Raises a card (context, question by card number, call) and blocks for the answer.
AskApproval = Callable[[ToolContext, Callable[[int], str], str], Awaitable[Approval]]
# Finishes a parked call once its card closes; what to tell its thread.
Settle = Callable[[int, Resolution], Awaitable[Outcome]]


class Parked(NamedTuple):
    """A parked card's number, and whether a squad's leader must escalate it first."""

    id: int
    held: bool


# Parks a card (context, question by card number, settle, notice, call). A notice
# tells a squad's leader of the call and lets it be held; an empty one asks the owner
# now.
ParkApproval = Callable[
    [ToolContext, Callable[[int], str], Settle, str, str], Awaitable[Parked]
]
_ALWAYS_ANSWERS = (Approval.HERE, Approval.EVERYWHERE)
AllowAlways = Callable[[str], None]


# Reads what the row a call moves holds now; None for a call that moves none.
ReadStored = Callable[[ToolCall], Awaitable[Mapping[str, object] | None]]


class RuleNotSaved(Exception):
    """An "always" rule could not be written where it belongs."""


@dataclass(frozen=True)
class Carded:
    """A call on its card, and what was true when the card was raised.

    Attributes:
        call: The call awaiting approval.
        via: The package whose pre_tool hook asked for the card.
        rule: Why the call is owner-only, or once-only as a judged call is; "always"
            then saves nothing.
        network: The directory of a call carded for a network grant.
        apps: Whether that call wants to make another app act.
        folder: The folder a write outside the chat's own is in; "always" covers
            files right in it.
        scope: What the tool's scope hook read for this card.
        reason: Why the card was asked, if its hook or rule said.
        stored: What the call acts on held when the card was raised. The owner sees it;
            the chat that called is not told.
        schedules: The identities of the schedules the reason names, in id order; a
            delete the card approves takes no other.
        shown: What the card shows beside the call's arguments; the chat that called
            is not told.
        granted: The tools beyond its chat's that the card listed; a spawn it
            approves hands on no other.
        replaces: The text the card showed as what the call replaces.
        always: The rule "always" saves on a card that is otherwise owner-only.
        covers: What that rule covers, in words.
        answered: Called once the owner answers the card.
    """

    call: ToolCall
    via: str | None = None
    rule: str | None = None
    network: str | None = None
    apps: bool = False
    folder: Path | None = None
    scope: str | None = None
    reason: str = ""
    stored: Mapping[str, object] | None = None
    schedules: tuple[str, ...] = ()
    shown: Mapping[str, object] = field(default_factory=dict)
    granted: tuple[str, ...] = ()
    replaces: str | None = None
    always: str | None = None
    covers: str = ""
    answered: Callable[[], None] | None = None

    def as_shown(self) -> ToolCall:
        """The call as the owner sees it."""
        stored = {} if self.stored is None else {"stored": dict(self.stored)}
        # First, so a long argument can't bury them nor one of theirs pose as them.
        given = {k: v for k, v in self.call.arguments.items() if k not in self.shown}
        arguments = {**self.shown, **given, **stored}
        return replace(self.call, arguments=arguments)


class RunNetworked(Protocol):
    """Runs a call that was granted the network."""

    def __call__(self, call: ToolCall, cwd: str, *, apps: bool) -> Awaitable[str]:
        """Run ``call`` in ``cwd``; ``apps`` lets it make other apps act too."""
        ...


@dataclass
class CardFlow:
    """Raises and finishes one session's cards.

    Attributes:
        policy: Says which rules "always" records.
        context: The session's thread, channel and subagent identity.
        ask: Raises a card and blocks for the answer.
        park: Raises a card without waiting; None blocks on ``ask``.
        on_always: Saves one rule for every chat (the config).
        post_tool: Screens the result of a call that ran after its parked card.
        record: Writes a call's outcome to the audit log.
        run: Runs a call the owner approved.
        run_networked: Runs one with network, in the given directory, and with other
            apps in reach only where its card said so.
        scope_value: Reads a hook-scoped call's current value.
        named: Gives the card a rule names for a call that wipes a session or moves a
            wake, as things are now; None for none.
        stored: Reads what the row a call moves holds, which every card of the call
            shows and the approved call is held to.
        here: The session store "always" saves this chat's rule to; None if the
            chat has none, so such a rule cannot be saved.
        here_only: Whether the chat reaches other people, so "always" only ever
            saves to this chat.
    """

    policy: GatePolicy
    context: ToolContext
    ask: AskApproval
    park: ParkApproval | None
    on_always: AllowAlways
    post_tool: PostTool | None
    record: Callable[[ToolCall, str], None]
    run: Callable[[Carded], Awaitable[str]]
    run_networked: RunNetworked
    scope_value: Callable[[ToolCall], Awaitable[str | None]]
    named: Callable[[ToolCall], Awaitable[Carded | None]]
    stored: ReadStored | None = None
    here: SessionFiles | None = None
    here_only: bool = False

    async def raise_card(self, carded: Carded) -> str:
        """Card a call: park it, or block for the answer and finish it.

        Args:
            carded: The call and why it is carded.

        Returns:
            The pending or held notice for a parked card; else the call's outcome.
        """
        carded = replace(carded, stored=await self._stored(carded.call))
        if self.park is None:
            answer = await self.ask(
                self._card_context(carded),
                self._question(carded),
                leader_call_text(carded.call),
            )
            self._record(carded, answer.value)
            if answer is Approval.DENY:
                return card_denied(carded.call.name, carded.reason)
            if moved := await self._moved(carded):
                return await self.raise_card(moved)
            # Unscreened here: the turn loop screens what a call returns.
            return await self._approved(carded, answer)
        # Only a call a hook stopped: the rest always need the owner.
        notice = ""
        if carded.via is not None:
            notice = held_notice(
                carded.call, carded.reason, carded.network, apps=carded.apps
            )
        return await self._parked(self.park, carded, notice)

    async def _parked(self, park: ParkApproval, carded: Carded, notice: str) -> str:
        """Park a call's card; what the model is told meanwhile."""
        self._record(carded, "pending")
        settle = partial(self._settle, park, carded)
        card = await park(
            self._card_context(carded),
            self._question(carded),
            settle,
            notice,
            leader_call_text(carded.call),
        )
        if card.held:
            self._record(carded, "held")
            return held_text(card.id, carded.reason)
        return pending_text(card.id, carded.reason)

    def _card_context(self, carded: Carded) -> ToolContext:
        """The context a call's card is raised in, naming whom a message is for."""
        call = carded.call
        to = recipients_of(call.arguments) if call.name == "send_msg" else None
        addressee = to.threads[0] if to else ""
        return replace(self.context, addressee=addressee, answered=carded.answered)

    def _question(self, carded: Carded) -> Callable[..., str]:
        """Build the card's question, taking its number when it has one."""
        call = carded.as_shown()
        subagent = self.context.subagent is not None
        to = self.context.thread_key if call.name == REPLY else ""
        if carded.network is not None:
            command = call.arguments.get("command", "")
            saves = tuple(self.policy.shell_rules(command, apps=carded.apps) or ())
            if carded.rule is not None:
                saves = ()  # a once-only card offers no "always"
            return partial(
                network_card_question,
                call,
                carded.network,
                apps=carded.apps,
                saves=saves,
                reason=carded.reason,
                subagent=subagent,
                here_only=self.here_only,
            )
        if carded.rule is not None and carded.always is None:
            return partial(
                card_question,
                call,
                once_only=True,
                reason=carded.reason,
                subagent=subagent,
                to=to,
            )
        if carded.always is not None:
            saved: str | None = carded.always
            covers: str | None = carded.covers
        elif carded.folder is not None:
            saved = folder_rule(carded.folder)
            covers = folder_words(carded.folder)
        else:
            saved = self.policy.rule_for(call, carded.scope)
            covers = send_words(call) if saved is not None else None
        return partial(
            card_question,
            call,
            saves=saved,
            covers=covers,
            no_scope=saved is None,
            unnamed_copy=saved is None and self.policy.copy_unnamed(call),
            reason=carded.reason,
            subagent=subagent,
            to=to,
            here_only=self.here_only,
        )

    async def _stored(self, call: ToolCall) -> Mapping[str, object] | None:
        """What the row a call moves holds now, if it moves one."""
        return await self.stored(call) if self.stored is not None else None

    async def _moved(self, carded: Carded) -> Carded | None:
        """The card to raise instead, if what an approved call acts on changed."""
        named = await self.named(carded.call) or carded
        stored = await self._stored(carded.call)
        # A row that is gone needs no new card: the tool says so.
        changed = stored is not None and stored != carded.stored
        if named.rule != carded.rule or changed:
            self.record(carded.call, "scope:changed")
            return replace(named, stored=stored)
        if carded.rule or carded.folder or carded.network is not None:
            return None
        now = await self.scope_value(carded.call)
        if now == carded.scope:
            return None
        self.record(carded.call, "scope:changed")
        return replace(carded, scope=now)

    async def _settle(
        self, park: ParkApproval, carded: Carded, card_id: int, resolution: Resolution
    ) -> Outcome:
        """Finish a parked call: what its thread is to be told."""
        call = carded.call
        if isinstance(resolution, Settled):
            self._record(carded, resolution.value)
            if resolution is Settled.WITHDRAWN:
                return pending_withdrawn(card_id, call)
            if resolution is Settled.RELOADED:
                return pending_reloaded(card_id, call)
            return pending_expired(card_id, call)
        self._record(carded, resolution.verdict.value)
        if resolution.verdict is Approval.DENY:
            return pending_denied(card_id, call, resolution.reason)
        if moved := await self._moved(carded):
            # The owner approved this call already, so they are asked again directly.
            return scope_changed(card_id, call, await self._parked(park, moved, ""))
        result = await self._approved(carded, resolution.verdict)
        # Read before the screen, which returns a plain string.
        sent_at = result.at if isinstance(result, SentText) else None
        if self.post_tool is not None:
            result = await self.post_tool(call, result)
        return pending_approved(card_id, call, result, sent_at)

    async def _approved(self, carded: Carded, answer: Approval) -> str:
        """Run a call its card approved; "always" saves its rules first.

        A once-only card saves nothing, and neither does a command that can't be
        read or a hook-scoped call with no value. A rule that cannot be saved
        still lets the call run once, and the result says so.
        """
        notice = "" if self._save(carded, answer) else RULE_UNSAVED
        call = carded.call
        if carded.network is not None:
            ran = await self.run_networked(call, carded.network, apps=carded.apps)
            return notice + ran
        result = await self.run(carded)
        # As it is without a notice: joining would drop a sent text's time.
        return notice + result if notice else result

    def _save(self, carded: Carded, answer: Approval) -> bool:
        """Save the rules an "always" answer names; False if one could not be saved."""
        try:
            for rule in self._rules_to_save(carded, answer):
                if answer is Approval.HERE or self.here_only:
                    self._save_here(rule)
                else:
                    self.on_always(rule)
        except (OSError, RuleNotSaved):
            self.record(carded.call, "rule:unsaved")
            return False
        return True

    def _rules_to_save(self, carded: Carded, answer: Approval) -> list[str]:
        """The rules an answer saves: only an "always" on a repeatable card."""
        if answer not in _ALWAYS_ANSWERS:
            return []
        if carded.always is not None:
            return [carded.always]
        if carded.rule is not None:
            return []
        call = carded.call
        if carded.network is not None:
            command = call.arguments.get("command", "")
            return self.policy.shell_rules(command, apps=carded.apps) or []
        if carded.folder is not None:
            return [folder_rule(carded.folder)]
        saved = self.policy.rule_for(call, carded.scope)
        return [] if saved is None else [saved]

    def _save_here(self, rule: str) -> None:
        """Add a rule to the call's own chat's "allow" list."""
        if self.here is None:
            raise RuleNotSaved("this chat has no settings to save to")
        self.here.add_rule(self.context.thread_key, "allow", rule)

    def _record(self, carded: Carded, state: str) -> None:
        kind = "" if carded.network is None else "network:"
        via, rule = carded.via, carded.rule
        prefix = f"hook:{via}:ask+" if via else f"{rule}+" if rule else ""
        self.record(carded.call, f"{kind}{prefix}card:{state}")
