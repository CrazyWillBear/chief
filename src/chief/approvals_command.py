"""``/approvals``: the owner's view of every approval card still waiting."""

import time

from chief.adapters.base import Message
from chief.approvals import ApprovalBroker
from chief.commands import CommandHandler
from chief.gate_policy import APPS_PREFIX, SHELL_PREFIX, GatePolicy
from chief.tools.shell.network import rule_key


def approvals_command(broker: ApprovalBroker, policy: GatePolicy) -> CommandHandler:
    """Build ``/approvals``: every card waiting on the owner, on any thread.

    ``/approvals rules`` lists the saved shell rules instead, with the broad ones
    marked. List-only on purpose: a command can arrive as a SYSTEM message whose
    text the agent wrote (a cron prompt), so answering stays on the card's thread.

    Args:
        broker: The broker holding the open cards.
        policy: The gate's policy, whose saved shell rules ``rules`` lists.

    Returns:
        The command handler.
    """

    async def approvals(args: str, message: Message) -> str:
        if args.strip() == "rules":
            return _saved_rules(policy)
        cards = [card for card in broker.open_cards() if not card.held]
        if not cards:
            return "no approvals waiting"
        now = time.monotonic()
        lines = []
        for card in cards:
            hours, minutes = divmod(int(now - card.opened) // 60, 60)
            age = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            first = card.question.strip().splitlines()[0][:120]
            moved = card.shown_in != card.thread_key
            where = f" (answer in {card.shown_in})" if moved else ""
            lines.append(f"#{card.id} {card.thread_key}{where} · {age} · {first}")
        lines.append("answer in that card's thread: yes N / no N")
        return "\n".join(lines)

    return approvals


def _saved_rules(policy: GatePolicy) -> str:
    kinds = (SHELL_PREFIX, APPS_PREFIX)
    saved = sorted(rule for rule in policy.approved if rule.startswith(kinds))
    if not saved:
        return "no saved shell rules"
    return "\n".join(
        [
            "saved shell rules:",
            *map(_rule_line, saved),
            "remove one: delete its line under gate.approved in config.yaml "
            "(rules saved before that: gate_approved.json in the data dir), "
            "then restart chief",
        ]
    )


def _rule_line(rule: str) -> str:
    """A saved shell rule, marked broad when it covers every run of its program."""
    words = rule.removeprefix(SHELL_PREFIX).removeprefix(APPS_PREFIX).split()
    if len(words) > 1 and rule_key(words) is not None:
        return f"  {rule}"
    return f"  {rule} — broad: covers every `{' '.join(words)}` command"
