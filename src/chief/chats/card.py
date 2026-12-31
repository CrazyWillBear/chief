"""The card that asks the owner to set a chat up, and the same list once it is done."""

from collections.abc import Mapping, Sequence
from typing import cast

from chief.agent.steering import SENDS_UNASKED
from chief.card_frame import CallQuestion
from chief.chats.setup import ChatPlan
from chief.gate_text import NO, YES, numbered_answers
from chief.monitors.transcript import quote

CHAT_SETUP = "chat_setup"


def called(plan: ChatPlan) -> str:
    """Name the person or group and the address it is told apart by.

    Both quoted, as other people choose them: they can't pass for more of a card.

    Args:
        plan: The chat's plan.
    """
    kind = "the group " if plan.target.is_group else ""
    return f"{kind}{quote(plan.target.name)} ({quote(plan.target.thread_key)})"


def parts(plan: ChatPlan) -> dict[str, str]:
    """List what the plan sets up, told apart from what is there already.

    Args:
        plan: The chat's plan.

    Returns:
        A line for each part, by what the part is.
    """
    lists, had = ", ".join(plan.lists) or "no permission group", ", ".join(plan.had)
    if plan.had == plan.lists:
        tools = f"{lists}, as now"
    else:
        tools = f"{lists} instead of {had}" if had else lists
    if plan.on:
        tools += f", and its own {', '.join(map(quote, plan.on))}"
    own = ", ".join(f"{k} {v}" for k, v in plan.permissions.entries().items())
    kept = ", as now" if plan.exists else ""
    shown = {
        "session": "the one there, with its history" if plan.exists else "a new one",
        "name": "saved in the contacts" if plan.saves_name else "",
        "tools": tools,
        "permissions": f"its own{kept}: {own}" if own else "",
        "monitor": _monitor(plan),
        "squad": _squad(plan),
    }
    return {part: line for part, line in shown.items() if line}


def _monitor(plan: ChatPlan) -> str:
    watch = plan.watch
    if watch is None:
        return "a new one, which wakes that session on every message there"
    line, says = f"#{watch.id}, as now", quote(watch.description)
    if watch.wake_thread != plan.target.thread_key:
        line = (
            f"the one there, monitor #{watch.id}, which wakes this session instead "
            f"of {quote(watch.wake_thread)}"
        )
        says = f"the usual words, no longer {says}"
    line += f"; each wake says {says}"
    if watch.judged:
        predicate = cast(Mapping[str, object], watch.stored["predicate"])
        name, label = (
            quote(str(predicate.get(k, ""))) for k in ("classifier", "fire_label")
        )
        line += f"; it wakes only on the messages classifier {name} labels {label}"
        if watch.instruction:
            line += f", asked {quote(watch.instruction)}"
    if watch.everywhere:
        line += "; it wakes also on what they say in groups"
    return line


def _squad(plan: ChatPlan) -> str:
    if plan.squad is not None:
        return f"joins {quote(plan.squad.name)}"
    return f"stays in {quote(plan.stays_in)}" if plan.stays_in else ""


def chat_question(
    plan: ChatPlan, steerable: Sequence[str], notes: Sequence[str], card_id: int
) -> CallQuestion:
    """Build the card.

    Args:
        plan: What a yes sets up.
        steerable: What the chat's tools and permissions would let its people steer,
            in words.
        notes: What else to weigh, a line each: the squad's notes and the packages'.
        card_id: The card's number.
    """
    listed = parts(plan)
    said = [plan.target.note] if plan.target.note else []
    if plan.namesakes:
        others = ", ".join(map(quote, plan.namesakes))
        said.append(f"the contacts have that name already: {others}")
    if plan.unasked:
        steerable = [*steerable, SENDS_UNASKED]
    if steerable:
        said.append(f"people there could steer: {', '.join(steerable)}")
    said += notes
    lines = [
        f"approve setting up a chat with {called(plan)} (#{card_id})?",
        *(f"{part}: {line}" for part, line in listed.items()),
        *(f"also: {note}" for note in said),
        numbered_answers(card_id, (YES, NO)),
    ]
    whom = "group" if plan.target.is_group else "person"
    return CallQuestion(
        "\n".join(lines),
        tool=CHAT_SETUP,
        title=f"Set up a chat with this {whom}?",
        args={"with": called(plan), **listed},
        note="\n".join(said),
    )
