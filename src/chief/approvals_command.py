"""``/approvals``: the owner's view of every approval card still waiting."""

import time
from collections.abc import Callable

from chief.adapters.base import Message
from chief.approvals import ApprovalBroker
from chief.card_frame import card_frame
from chief.commands import CommandHandler
from chief.dispatch import WEB_CHANNEL
from chief.gate_policy import APPS_PREFIX, SHELL_PREFIX, GatePolicy
from chief.owner import WEB_MAIN
from chief.tools.shell.network import rule_key


def approvals_command(
    broker: ApprovalBroker,
    policy: GatePolicy,
    show: Callable[[str, dict[str, object]], None],
) -> CommandHandler:
    """Build ``/approvals``: every card waiting on the owner, on any thread.

    In Main on the web the cards themselves are shown, to be answered by their
    buttons; elsewhere they are listed. ``/approvals rules`` lists the saved shell
    rules instead, with the broad ones marked. The command answers nothing on
    purpose: it can arrive as a SYSTEM message whose text the agent wrote (a cron
    prompt).

    Args:
        broker: The broker holding the open cards.
        policy: The gate's policy, whose saved shell rules ``rules`` lists.
        show: Sends a frame to the pages watching a thread.

    Returns:
        The command handler.
    """

    async def approvals(args: str, message: Message) -> str:
        if args.strip() == "rules":
            return _saved_rules(policy)
        cards = [card for card in broker.open_cards() if not card.held]
        if not cards:
            return "no approvals waiting"
        if message.channel == WEB_CHANNEL and message.thread_key == WEB_MAIN:
            for card in cards:
                here = {"thread": WEB_MAIN, "from": card.thread_key}
                show(WEB_MAIN, card_frame(card) | here)
            return f"approvals waiting: {len(cards)}"
        now = time.monotonic()
        lines = []
        for card in cards:
            hours, minutes = divmod(int(now - card.opened) // 60, 60)
            age = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            first = card.question.strip().splitlines()[0][:120]
            moved = card.shown_in != card.thread_key
            where = f" (answer in {card.shown_in})" if moved else ""
            lines.append(f"#{card.id} {card.thread_key}{where} · {age} · {first}")
        lines.append("answer in that card's thread: yes N / no N, or all in Main")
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
            "then /reload",
        ]
    )


def _rule_line(rule: str) -> str:
    """A saved shell rule, marked broad when it covers every run of its program."""
    words = rule.removeprefix(SHELL_PREFIX).removeprefix(APPS_PREFIX).split()
    if len(words) > 1 and rule_key(words) is not None:
        return f"  {rule}"
    return f"  {rule} — broad: covers every `{' '.join(words)}` command"
