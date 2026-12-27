"""``/approvals``: the owner's view of every approval card still waiting."""

import time

from chief.adapters.base import Message
from chief.approvals import ApprovalBroker
from chief.commands import CommandHandler


def approvals_command(broker: ApprovalBroker) -> CommandHandler:
    """Build ``/approvals``: every card waiting on the owner, on any thread.

    List-only on purpose: a command can arrive as a SYSTEM message whose text
    the agent wrote (a cron prompt), so answering stays on the card's thread.

    Args:
        broker: The broker holding the open cards.

    Returns:
        The command handler.
    """

    async def approvals(args: str, message: Message) -> str:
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
