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
subagent's calls follow its parent thread's mode, judged on its own transcript
with its parent's brief always pinned on top (the brief stands in for the
owner's ask: handing it over was itself a judged ``spawn_agent`` call).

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

from chief.classifiers import ClassifierError
from chief.decision_records import DECISIONS_DIR, DecisionRecords
from chief.hooks import HookContext, PackageHookRegistrar, Ruling, Verdict
from chief.hooks.pretool import Turn
from chief.provider.base import SENDER_KEY, ToolCall
from chief.tools import ToolContext

CLASSIFIER = "tool-approval"
# Before the current turn the judge reads the owner's last messages, however
# many steps lie between, each with the block it answers, and the last few
# blocks from anyone else.
OWNER_MESSAGES = 20
CONTEXT_MESSAGES = 10
# Per-message caps (head and tail kept), so a pasted file cannot flood the judge.
# The larger is for whoever sets the task: the owner, or a subagent's parent.
TASK_CHARS = 4_000
MESSAGE_CHARS = 1_000
# The whole input: TypeSafe takes 32k tokens for it plus one question.
INPUT_CHARS = 80_000
# Stands where blocks were left out to fit. Bodies are escaped, so only code
# can write it.
OMITTED = "<messages-left-out/>"
# A call longer than this is never judged: the owner gets a card. Clipping it
# would let the judge pass arguments it never saw (the model picks key order).
CALL_CHARS = 20_000
KNOWN_SENDERS = ("owner", "peer", "system", "agent")

TOO_LONG = "the call is too long for the risk check to read whole"
JUDGE_FAILED = "the risk check could not run"


class Modes:
    """The global auto-mode default and per-thread pins, persisted as JSON."""

    def __init__(self, path: Path) -> None:
        """Load the modes file, or start with auto mode off everywhere.

        Args:
            path: The JSON file the modes persist to.
        """
        self._path = path
        data = json.loads(path.read_text()) if path.exists() else {}
        self.global_on: bool = bool(data.get("global", False))
        self.sessions: dict[str, bool] = {
            str(k): bool(v) for k, v in data.get("sessions", {}).items()
        }

    def on(self, thread_key: str) -> bool:
        """Report whether auto mode applies to a thread (its pin beats global)."""
        return self.sessions.get(thread_key, self.global_on)

    def save(self) -> None:
        """Write the modes back to disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {"global": self.global_on, "sessions": self.sessions}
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
    limit = TASK_CHARS if sender in ("owner", "agent") else MESSAGE_CHARS
    body = html.escape(_clip(text, limit))
    return f'<message from="{sender}">\n{body}\n</message>'


def _render_call(call: ToolCall) -> str:
    arguments = json.dumps(call.arguments, default=str)
    return f"{call.name}({arguments})"


def _render(message: dict[str, Any]) -> str | None:
    """Render one transcript message as a judge block; None to leave it out."""
    if message.get("role") == "user":
        sender = message.get(SENDER_KEY)
        label = sender if sender in KNOWN_SENDERS else "unknown"
        return _block(label, str(message.get("content") or ""))
    if message.get("role") == "assistant":
        calls = [
            f"[called {c['function']['name']}({c['function']['arguments']})]"
            for c in message.get("tool_calls") or []
        ]
        text = "\n".join([str(message.get("content") or ""), *calls]).strip()
        return _block("assistant", text) if text else None
    return None  # system prompt and tool results: never shown to the judge


def _is_brief(message: dict[str, Any]) -> bool:
    return message.get("role") == "user" and message.get(SENDER_KEY) == "agent"


# One transcript block: whether the owner wrote it, and its text.
Block = tuple[bool, str]


def _recent(blocks: list[Block]) -> list[Block]:
    """Pick what the judge reads of the earlier turns, in order."""
    owner = [i for i, (mine, _) in enumerate(blocks) if mine][-OWNER_MESSAGES:]
    other = [i for i, (mine, _) in enumerate(blocks) if not mine][-CONTEXT_MESSAGES:]
    # "yes, do it" says nothing without the question before it.
    answered = [i - 1 for i in owner if i > 0]
    return [blocks[i] for i in sorted({*owner, *answered, *other})]


def _fit(blocks: list[Block], room: int) -> list[str]:
    """A text per block, the oldest blanked to fit, the owner's last of all."""
    texts = [text for _, text in blocks]
    size = sum(len(text) + 2 for text in texts)
    if size <= room:
        return texts
    size += len(OMITTED) + 2
    dropped = []
    # A stable sort: everyone else's oldest first, then the owner's oldest.
    for i in sorted(range(len(blocks)), key=lambda i: blocks[i][0]):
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
    brief = next((m for m in turn.messages if _is_brief(m)), None)
    head = [f"<session>{html.escape(session)}</session>"]
    head += [f"<brief>\n{_render(brief)}\n</brief>"] if brief else []
    earlier: list[Block] = []
    current: list[Block] = []
    for i, message in enumerate(turn.messages):
        if message is not brief and (text := _render(message)):
            side = earlier if i < turn.start else current
            owner = message["role"] == "user" and message.get(SENDER_KEY) == "owner"
            side.append((owner, text))
    earlier = _recent(earlier)
    tail = f"<call>\n{html.escape(_render_call(call))}\n</call>"
    frame = [*head, "<current-turn>", "</current-turn>", tail]
    texts = _fit(earlier + current, INPUT_CHARS - len("\n\n".join(frame)) - 2)
    before, during = texts[: len(earlier)], texts[len(earlier) :]
    blocks = [*head, *filter(None, before), "<current-turn>"]
    blocks += [*filter(None, during), "</current-turn>", tail]
    return "\n\n".join(blocks)


def judgeable(call: ToolCall) -> bool:
    """Report whether a call is short enough for the judge to see whole."""
    return len(_render_call(call)) <= CALL_CHARS


def register(context: HookContext, hooks: PackageHookRegistrar) -> None:
    """Wire the pre_tool judge and the two mode commands.

    Args:
        context: The package's hook context.
        hooks: Registrar the hook and commands are registered on.
    """
    modes = Modes(context.data_dir / "modes.json")
    model = context.models.get("approval")
    records = DecisionRecords(context.data_dir / Path(DECISIONS_DIR).name)

    @hooks.pre_tool
    async def judge(
        call: ToolCall, tool_context: ToolContext, turn: Turn
    ) -> Verdict | Ruling | None:
        if not modes.on(tool_context.thread_key):
            return None
        if not judgeable(call):
            return Ruling(Verdict.ASK, TOO_LONG)
        text = judge_input(call, tool_context.thread_key, turn)
        checked = None
        try:
            checked = await context.classifier.check(CLASSIFIER, text, model=model)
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
        return global_command(modes, args)

    @hooks.command("auto-mode-this-session")
    async def auto_mode_session(args: str, message: Any) -> str:
        return session_command(modes, message.thread_key, args)


def _pins(modes: Modes, on: bool) -> list[str]:
    return sorted(k for k, v in modes.sessions.items() if v is on)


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
        if words[1:]:
            wiped = sorted(modes.sessions)
            modes.sessions.clear()
            modes.save()
            if wiped:
                lines.append("cleared session overrides: " + ", ".join(wiped))
            return "\n".join(lines)
        modes.save()
    else:
        return "usage: /auto-mode [on|off] [override]"
    for on in (False, True):
        if pinned := _pins(modes, on):
            lines.append(f"still on {_label(on)}: " + ", ".join(pinned))
    return "\n".join(lines)


def session_command(modes: Modes, thread_key: str, args: str) -> str:
    """Handle ``/auto-mode-this-session [on|off|clear]``.

    Args:
        modes: The live modes.
        thread_key: The thread the command was sent in.
        args: The argument text.

    Returns:
        The reply for the owner.
    """
    word = args.strip().lower()
    if word in ("on", "off"):
        modes.sessions[thread_key] = word == "on"
        modes.save()
    elif word == "clear":
        modes.sessions.pop(thread_key, None)
        modes.save()
    elif word:
        return "usage: /auto-mode-this-session [on|off|clear]"
    pinned = thread_key in modes.sessions
    source = "pinned for this session" if pinned else "following global"
    return f"auto mode is {_label(modes.on(thread_key))} here ({source})"
