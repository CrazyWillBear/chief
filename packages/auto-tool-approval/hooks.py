"""auto-tool-approval: scored risk checks stand in for most approval cards.

While auto mode is on for a thread, the ``pre_tool`` hook sends each judged call
(networked shell, messages to non-owners, web posts, purchases/trades, and
whatever else core did not settle) to the ``tool-approval`` classifier with the
recent conversation. The classifier file declares the checks, each with its own
threshold and reason. If none trips the call runs; otherwise the owner gets a
card naming those that did. The hook never refuses a call. A classifier failure
is a card too. While the mode is off the hook abstains and the gate behaves
exactly as without this package.

Mode is a global default plus per-thread pins, persisted in the package's data
dir and set only by owner slash commands (commands never reach strangers). A
squad has one setting for its leader and members, on by default and set in the
leader's thread; it starts on the pin of the chat it was made from, and a session's
own pin waits until it leaves. A member whose chat has someone other than the owner
in it keeps its own setting instead, as in no squad. A subagent's calls
follow its parent thread's mode, judged on its own transcript with its parent's
brief always pinned on top (the brief stands in for the owner's ask: handing it
over was itself a judged ``spawn_agent`` call).

What directs the session told it (``lead`` messages: from its squad's leader, the
proxy that speaks to the owner for it, or a session the owner verified) counts like a
brief.
The last few are read from the saved messages, so a compaction hides none.

The classifier sees user and assistant messages, never tool results: those are
the text an attacker writes. A call too long to show whole gets a card. Every
block's ``from`` label comes from the message's stored sender (``SENDER_KEY``),
and every body is HTML-escaped, so no text can forge an owner block.

Each judged call is recorded for a week (``chief.decision_records``), which
``report_decisions.py`` reads.
"""

import html
import json
from pathlib import Path
from typing import Any

from chief.adapters.base import OWNER
from chief.classifiers import ClassifierError
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.hooks import HookContext, PackageHookRegistrar, Ruling, Verdict
from chief.hooks.context import SessionFacts, SquadSeat
from chief.hooks.pretool import Turn
from chief.provider.base import SENDER_KEY, ToolCall
from chief.provider.images import MAIL_ID_KEY
from chief.tools import ToolContext

CLASSIFIER = "tool-approval"
# Before the current turn the judge reads the owner's last messages, however
# many steps lie between, and its squad leader's, each with the block it
# answers, and the last few blocks from anyone else.
OWNER_MESSAGES = 20
LEAD_MESSAGES = 5  # counting any in the current turn, which is shown whole
CONTEXT_MESSAGES = 10
# Per-message caps (head and tail kept), so a pasted file cannot flood the judge.
# The larger is for whoever sets the task: the owner, a squad's leader, or a
# subagent's parent.
TASK_CHARS = 4_000
MESSAGE_CHARS = 1_000
# The whole input: TypeSafe takes 32k tokens for it plus one question.
INPUT_CHARS = 80_000
# Stands where blocks were left out to fit. Bodies are escaped, so only code
# can write it.
OMITTED = "<messages-left-out/>"
# A call longer than this, as written, is never judged: the owner gets a card.
# Clipping it would let the judge pass arguments it never saw (the model picks
# key order).
CALL_CHARS = 20_000
# The same limit for the call as the judge reads it, HTML-escaped. Escaping
# grows quotes several-fold, so a quote-heavy call can be long here and short raw.
CALL_ESCAPED_CHARS = 60_000
KNOWN_SENDERS = ("owner", "lead", "peer", "system", "agent")
# Whose blocks go last when the input is too long.
KEPT_SENDERS = ("owner", "lead")

TOO_LONG = "the call is too long for the risk check to read whole"
JUDGE_FAILED = "the risk check could not run"


class Modes:
    """The global switch, the squads' settings, and each chat's own setting.

    A chat's own setting lives in its Settings.yaml (``auto``), where the owner
    can see it. ``sessions`` is what the release before kept in this file: each
    old pin is copied into its chat once (``copy_pins``), and ``moved`` lists the
    chats already copied, which read from their files alone from then on.
    """

    def __init__(self, path: Path, chats: SessionFacts) -> None:
        """Load the modes file, or start with auto mode off everywhere.

        Args:
            path: The JSON file the modes persist to.
            chats: Each chat's own setting, read and written through core.
        """
        self._path = path
        self._chats = chats
        data = json.loads(path.read_text()) if path.exists() else {}
        self.global_on: bool = bool(data.get("global", False))
        self.sessions: dict[str, bool] = {
            str(k): bool(v) for k, v in data.get("sessions", {}).items()
        }
        self.moved: set[str] = {str(k) for k in data.get("moved", [])}
        self.squads_on: bool = bool(data.get("squads_on", True))
        # By SquadSeat.key; None is a squad seen before that follows squads_on.
        self.squads: dict[str, bool | None] = {
            str(k): None if v is None else bool(v)
            for k, v in data.get("squads", {}).items()
        }

    def pin(self, thread_key: str) -> bool | None:
        """Return a chat's own setting, or None when it follows the global switch.

        An old pin not copied yet reads as off: a chat is never auto by accident.
        """
        if thread_key in self.sessions and thread_key not in self.moved:
            return False
        return self._chats.auto(thread_key)

    def on(self, thread_key: str, seat: SquadSeat | None = None) -> bool:
        """Report whether auto mode applies to a thread.

        Args:
            thread_key: The thread.
            seat: Its squad, whose setting then stands in for its own.
        """
        if seat is None:
            pinned = self.pin(thread_key)
            return self.global_on if pinned is None else pinned
        chosen = self.squads.get(seat.key)
        return self.squads_on if chosen is None else chosen

    def set_chat(self, thread_key: str, value: bool | None) -> None:
        """Store a chat's own setting (None clears it) and mark the chat as moved.

        Args:
            thread_key: The chat.
            value: True or False, or None to follow the global switch again.

        Raises:
            OSError: The chat's file could not be written; nothing changes.
        """
        self._chats.set_auto(thread_key, value)
        self.moved.add(thread_key)
        self.save()

    def pend(self, thread_key: str, value: bool) -> None:
        """Keep a chat's setting for a later boot, since its file cannot take it now.

        Until then the chat is off, as an old pin not yet copied is.
        """
        self.moved.discard(thread_key)
        self.sessions[thread_key] = value
        self.save()

    def known(self) -> set[str]:
        """The chats that may hold a setting: old pins and chats with a file setting."""
        return self.sessions.keys() | set(self._chats.with_auto())

    def copy_pins(self) -> None:
        """Give each old pin to its chat's file, once.

        A pin is written even when the chat has no folder yet; boot removes that
        folder again if no chat has the key. A chat whose file cannot be written
        stays pending, and the owner is told by the chat's file problems.
        """
        pending = sorted(self.sessions.keys() - self.moved)
        for thread_key in pending:
            try:
                # An unusable file reads as off, so its write is tried anyway.
                unusable = self._chats.unusable(thread_key) is not None
                if unusable or self._chats.auto(thread_key) is None:
                    self._chats.set_auto(thread_key, self.sessions[thread_key])
            except OSError:
                continue
            self.moved.add(thread_key)
        if pending:
            self.save()

    def adopt(self, seat: SquadSeat) -> None:
        """Start a squad not seen before on the setting of the chat it came from.

        That is the chat whose session made it, else its leader's. Only once: a
        later leader's pin must not change the squad's setting.

        Args:
            seat: The squad.
        """
        if seat.key in self.squads:
            return
        self.squads[seat.key] = self.pin(seat.origin or seat.leader)
        self.save()

    def save(self) -> None:
        """Write the modes back to disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "global": self.global_on,
            "sessions": self.sessions,
            "moved": sorted(self.moved),
            "squads_on": self.squads_on,
            "squads": self.squads,
        }
        self._path.write_text(json.dumps(data, indent=2, sort_keys=True))


def _label(on: bool) -> str:
    return "auto" if on else "manual"


def _clip(text: str, limit: int) -> str:
    # Head and tail: a long owner message usually ends with the actual ask.
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[… {len(text) - limit} chars cut …]\n{text[-half:]}"


def _block(sender: str, text: str) -> str:
    limit = TASK_CHARS if sender in ("agent", *KEPT_SENDERS) else MESSAGE_CHARS
    body = html.escape(_clip(text, limit))
    return f'<message from="{sender}">\n{body}\n</message>'


def _render_call(call: ToolCall) -> str:
    arguments = json.dumps(call.arguments, default=str)
    return f"{call.name}({arguments})"


def _sender(message: dict[str, Any]) -> str:
    if message.get("role") != "user":
        return "assistant"
    sender = message.get(SENDER_KEY)
    return sender if sender in KNOWN_SENDERS else "unknown"


def _render(message: dict[str, Any]) -> str | None:
    """Render one transcript message as a judge block; None to leave it out."""
    if message.get("role") == "user":
        return _block(_sender(message), str(message.get("content") or ""))
    if message.get("role") == "assistant":
        calls = [
            f"[called {c['function']['name']}({c['function']['arguments']})]"
            for c in message.get("tool_calls") or []
        ]
        text = "\n".join([str(message.get("content") or ""), *calls]).strip()
        return _block("assistant", text) if text else None
    return None  # system prompt and tool results: never shown to the judge


# One transcript block: who wrote it, and its text.
Block = tuple[str, str]


def _recent(blocks: list[Block], leads: int) -> list[Block]:
    """Pick what the judge reads of the earlier turns, in order.

    ``leads`` is how many of the leader's messages it still has room for.
    """
    owner = [i for i, (who, _) in enumerate(blocks) if who == "owner"]
    lead = [i for i, (who, _) in enumerate(blocks) if who == "lead"]
    other = [i for i, (who, _) in enumerate(blocks) if who not in KEPT_SENDERS]
    old_leads = set(lead[: max(0, len(lead) - leads)])
    kept = {*owner[-OWNER_MESSAGES:], *lead} - old_leads
    # "yes, do it" says nothing without the question before it.
    answered = {i - 1 for i in kept if i > 0} - old_leads
    return [blocks[i] for i in sorted({*kept, *answered, *other[-CONTEXT_MESSAGES:]})]


def _fit(blocks: list[Block], room: int) -> list[str]:
    """A text per block, the oldest blanked to fit, ``KEPT_SENDERS``' last."""
    texts = [text for _, text in blocks]
    size = sum(len(text) + 2 for text in texts)
    if size <= room or not blocks:
        return texts
    size += len(OMITTED) + 2
    dropped = []
    # A stable sort: everyone else's oldest first, then the kept ones' oldest.
    for i in sorted(range(len(blocks)), key=lambda i: blocks[i][0] in KEPT_SENDERS):
        if size <= room:
            break
        dropped.append(i)
        size -= len(texts[i]) + 2
        texts[i] = ""
    texts[min(dropped)] = OMITTED
    return texts


def judge_input(call: ToolCall, session: str, turn: Turn) -> str:
    """Build the classifier input: the session, the recent conversation, the call.

    The current turn is everything from ``turn.start``, so a message injected
    mid-turn never cuts it short. A subagent's brief (its first ``agent``
    message) leads in a ``<brief>`` block, whatever the window or the bound.

    Args:
        call: The call to judge; at most ``CALL_CHARS`` rendered (the caller
            checks, see :func:`judgeable`).
        session: The thread key, so the prompt can carry per-session rules.
        turn: The turn so far.

    Returns:
        The escaped, sender-labelled text the classifier reads.
    """
    brief = next((m for m in turn.messages if _sender(m) == "agent"), None)
    head = [f"<session>{html.escape(session)}</session>"]
    head += [f"<brief>\n{_render(brief)}\n</brief>"] if brief else []
    earlier: list[Block] = []
    current: list[Block] = []
    for i, message in enumerate(turn.messages):
        if message is not brief and (text := _render(message)):
            side = earlier if i < turn.start else current
            side.append((_sender(message), text))
    told_now = sum(who == "lead" for who, _ in current)
    earlier = _recent(earlier, max(0, LEAD_MESSAGES - told_now))
    tail = f"<call>\n{html.escape(_render_call(call))}\n</call>"
    frame = [*head, "<current-turn>", "</current-turn>", tail]
    texts = _fit(earlier + current, INPUT_CHARS - len("\n\n".join(frame)) - 2)
    before, during = texts[: len(earlier)], texts[len(earlier) :]
    blocks = [*head, *filter(None, before), "<current-turn>"]
    blocks += [*filter(None, during), "</current-turn>", tail]
    return "\n\n".join(blocks)


def _restore(turn: Turn, instructions: list[dict[str, Any]]) -> Turn:
    """Put instructions a compaction folded away back in front of the transcript."""
    present = {message.get(MAIL_ID_KEY) for message in turn.messages}
    folded = [m for m in instructions if m[MAIL_ID_KEY] not in present]
    return Turn([*folded, *turn.messages], turn.start + len(folded))


def judgeable(call: ToolCall) -> bool:
    """Report whether a call is short enough for the judge to see whole."""
    rendered = _render_call(call)
    return (
        len(rendered) <= CALL_CHARS and len(html.escape(rendered)) <= CALL_ESCAPED_CHARS
    )


def register(context: HookContext, hooks: PackageHookRegistrar) -> None:
    """Wire the pre_tool judge and the two mode commands.

    Args:
        context: The package's hook context.
        hooks: Registrar the hook and commands are registered on.
    """
    modes = Modes(context.data_dir / "modes.json", context.sessions)
    modes.copy_pins()
    records = DecisionRecords(context.data_dir / Path(DECISIONS_DIR).name)

    async def seat_of(thread_key: str, made_now: bool = False) -> SquadSeat | None:
        seat = await context.squads.seat(thread_key)
        if seat is None or seat.outside:
            return None  # a chat with other people keeps its own setting
        if seat.key in modes.squads:
            return seat
        if seat.origin and not made_now:
            # The read as it was made failed, and its chat's pin may have changed.
            modes.squads[seat.key] = False
            modes.save()
        else:
            modes.adopt(seat)
        return seat

    @hooks.covers
    async def on(thread_key: str) -> bool:
        # Core asks this of a new leader as a squad is made, whether by an agent,
        # `/squad new` or the web page.
        return modes.on(thread_key, await seat_of(thread_key, made_now=True))

    @hooks.keeps_cards
    async def pinned_off(thread_key: str) -> bool:
        return modes.pin(thread_key) is False

    async def choice_for_new(maker_thread: str) -> bool | None:
        # A new chat copies what its maker's setting gives now: a squad's current
        # setting, else the maker's own pin. With neither, it follows the global.
        seat = await seat_of(maker_thread)
        return modes.pin(maker_thread) if seat is None else modes.on(maker_thread, seat)

    @hooks.chat_card
    async def says_auto(
        thread_key: str, name: str, is_group: bool, maker_thread: str | None
    ) -> str | None:
        if maker_thread is None:
            on = modes.on(thread_key, await seat_of(thread_key))
            what = "auto mode is on there already"
        else:
            choice = await choice_for_new(maker_thread)
            on = modes.global_on if choice is None else choice
            what = "auto mode will be on there, as in the chat that asks"
        if not on:
            return None
        return f"{what}, so it may text people without a card if no risk check trips"

    @hooks.session_made
    async def copy_choice(new_thread: str, maker_thread: str) -> None:
        # A squad that cannot be read starts the new chat off, not on the global.
        # Off first, so a lookup that hangs or a crash leaves the chat off. A chat
        # that cannot be written is pended off until a later boot.
        try:
            modes.set_chat(new_thread, False)
        except OSError:
            modes.pend(new_thread, False)
        try:
            choice = await choice_for_new(maker_thread)
        except Exception:
            context.logger.exception("squad lookup failed; the new chat starts off")
            choice = False
        try:
            modes.set_chat(new_thread, choice)
        except OSError:
            modes.pend(new_thread, bool(choice))

    @hooks.pre_tool
    async def judge(
        call: ToolCall, tool_context: ToolContext, turn: Turn
    ) -> Verdict | Ruling | None:
        thread_key = tool_context.thread_key
        if not modes.on(thread_key, await seat_of(thread_key)):
            return None
        if not judgeable(call):
            return Ruling(Verdict.ASK, TOO_LONG)
        if tool_context.subagent is None:  # one works from its brief instead
            told = await context.squads.instructions(thread_key, LEAD_MESSAGES)
            turn = _restore(turn, told)
        text = judge_input(call, thread_key, turn)
        checked = None
        try:
            checked = await context.classifier.check(CLASSIFIER, text)
        except ClassifierError:
            context.logger.warning("tool-approval judge failed; asking the owner")
            return Ruling(Verdict.ASK, JUDGE_FAILED)
        finally:
            # A judge that timed out or raised is recorded too.
            records.add(call, tool_context, text, checked)
        if not checked.tripped:
            return Verdict.ALLOW
        reasons = "; ".join(f"{c.name}: {c.reason}" for c in checked.tripped)
        return Ruling(Verdict.ASK, reasons)

    @hooks.command("auto-mode")
    async def auto_mode(args: str, message: Any) -> str:
        if message.sender != OWNER:
            return "error: only the owner can /auto-mode."
        return global_command(modes, args)

    @hooks.command("auto-mode-this-session")
    async def auto_mode_session(args: str, message: Any) -> str:
        if message.sender != OWNER:
            return "error: only the owner can /auto-mode-this-session."
        seat = await seat_of(message.thread_key)
        return session_command(modes, message.thread_key, args, seat)


def _pins(modes: Modes, on: bool) -> list[str]:
    return sorted(t for t in modes.known() if modes.pin(t) is on)


def _clear_chats(modes: Modes) -> tuple[list[str], list[str]]:
    """Clear every chat's own setting.

    Returns:
        The chats that had one, and the chats whose file could not be cleared.
    """
    cleared: list[str] = []
    kept: list[str] = []
    for thread_key in sorted(modes.known()):
        if modes.pin(thread_key) is None:
            continue
        try:
            modes.set_chat(thread_key, None)
        except OSError:
            kept.append(thread_key)
        else:
            cleared.append(thread_key)
    return cleared, kept


def global_command(modes: Modes, args: str) -> str:
    """Handle ``/auto-mode [on|off] [override]``.

    Args:
        modes: The live modes.
        args: The argument text.

    Returns:
        The reply for the owner.
    """
    words = args.lower().split()
    if not words:
        lines = [f"auto mode is {_label(modes.global_on)} globally"]
    elif words[0] in ("on", "off") and words[1:] in ([], ["override"]):
        modes.global_on = words[0] == "on"
        lines = [f"auto mode is now {_label(modes.global_on)} globally"]
        if modes.global_on or words[1:]:
            modes.squads_on = modes.global_on
        if words[1:]:
            cleared, kept = _clear_chats(modes)
            modes.squads = dict.fromkeys(modes.squads)
            modes.save()
            if cleared:
                lines.append("cleared session overrides: " + ", ".join(cleared))
            if kept:
                lines.append(
                    "could not be cleared, so these keep their own setting: "
                    + ", ".join(kept)
                )
            return "\n".join(lines)
        modes.save()
    else:
        return "usage: /auto-mode [on|off] [override]"
    for on in (False, True):
        if pinned := _pins(modes, on):
            lines.append(f"still on {_label(on)}: " + ", ".join(pinned))
    chosen = any(on is not None for on in modes.squads.values())
    if chosen or modes.squads_on != modes.global_on:
        default = _label(modes.squads_on)
        lines.append(f"squads are on {default} unless a squad has its own setting")
    return "\n".join(lines)


def session_command(
    modes: Modes, thread_key: str, args: str, seat: SquadSeat | None = None
) -> str:
    """Handle ``/auto-mode-this-session [on|off|clear]``.

    In a squad it is the whole squad's setting, changed in the leader's thread.

    Args:
        modes: The live modes.
        thread_key: The thread the command was sent in.
        args: The argument text.
        seat: The thread's squad, if it is in one.

    Returns:
        The reply for the owner.
    """
    word = args.strip().lower()
    if word not in ("", "on", "off", "clear"):
        return "usage: /auto-mode-this-session [on|off|clear]"
    if word and seat is not None and thread_key != seat.leader:
        return (
            f"error: squad {seat.name} has one auto mode setting; change it in its "
            f"leader's chat, {seat.leader}"
        )
    if word and seat is not None:
        modes.squads[seat.key] = None if word == "clear" else word == "on"
        modes.save()
    elif word:
        try:
            modes.set_chat(thread_key, None if word == "clear" else word == "on")
        except OSError as error:
            return f"error: auto mode could not be saved here: {error}"
    if seat is not None:
        chosen = modes.squads.get(seat.key) is not None
        source = "the squad's own setting" if chosen else "squad default"
        label = _label(modes.on(thread_key, seat))
        return f"auto mode is {label} for squad {seat.name} ({source})"
    pinned = modes.pin(thread_key) is not None
    source = "pinned for this session" if pinned else "following global"
    return f"auto mode is {_label(modes.on(thread_key))} here ({source})"
