"""``/approvals``: the owner's view of every approval card still waiting."""

import time

from chief.adapters.base import Message
from chief.approvals import ApprovalBroker, Card
from chief.commands import CommandHandler
from chief.gate_policy import SHELL_PREFIX, GatePolicy


def approvals_command(broker: ApprovalBroker, policy: GatePolicy) -> CommandHandler:
    """Build ``/approvals``: the cards waiting on the owner, then saved shell rules.

    List-only on purpose: a command can arrive as a SYSTEM message whose text
    the agent wrote (a cron prompt), so answering stays on the card's thread.

    Args:
        broker: The broker holding the open cards.
        policy: The gate's policy, whose saved shell rules are listed.

    Returns:
        The command handler.
    """

    async def approvals(args: str, message: Message) -> str:
        cards = [card for card in broker.open_cards() if not card.held]
        lines = ["no approvals waiting"] if not cards else _card_lines(cards)
        saved = sorted(
            rule for rule in policy.approved if rule.startswith(SHELL_PREFIX)
        )
        if saved:
            lines += ["saved shell rules:", *map(_rule_line, saved)]
            lines.append(
                "remove one: delete its line under gate.approved in config.yaml "
                "(rules saved before that: gate_approved.json in the data dir), "
                "then restart chief"
            )
        return "\n".join(lines)

    return approvals


def _card_lines(cards: list[Card]) -> list[str]:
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
    return lines


def _rule_line(rule: str) -> str:
    """A saved shell rule; one that names only a program covers every run of it."""
    words = rule.removeprefix(SHELL_PREFIX).split()
    if len(words) > 2:
        return f"  {rule}"
    return f"  {rule} — broad: covers every `{' '.join(words)}` command"
