"""``suggest_change``: chief suggests a new Soul.md or global Instructions.md.

Nothing is written before the owner's yes on a card showing the old and new text.
The card is owner-only: no hook, saved rule or squad leader answers it. The one
exception is Soul's own "always" rule, which counts only in a chat where the owner
is the only person. The Instructions card never offers it.
"""

from pathlib import Path

from chief.agent.manager import SessionManager
from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.gate import OwnerCard, OwnerRule
from chief.gate_policy import GatePolicy
from chief.persistence.instructions_edit import (
    InstructionsChanged,
    InstructionsError,
    check_instructions,
    replace_instructions,
)
from chief.persistence.session_files import SessionFiles, read_instructions
from chief.private_file import DamagedFile
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

SUGGEST = "suggest_change"
#: What may be suggested, by the name the tool takes.
PROMPT_FILES = {"soul": SOUL_PATH, "instructions": INSTRUCTIONS_PATH}
#: The only rule that lets a suggestion through without a card.
SOUL_ALWAYS = f"{SUGGEST}(soul)"
_ALWAYS_COVERS = "changes to Soul.md suggested in chats with nobody but you"

_SPEC = ToolSpec(
    name=SUGGEST,
    description=(
        "Suggest a change to your Soul.md (`soul`: your character) or to the global "
        "Instructions.md (`instructions`: the owner's orders to every chat and "
        "subagent). `new_text` is the whole new file, not a patch: keep what should "
        "stay. The owner sees the old and new text and nothing is written before a "
        "yes. This is the only way you change either file."
    ),
    parameters={
        "type": "object",
        "properties": {
            "file": {"type": "string", "enum": list(PROMPT_FILES)},
            "new_text": {"type": "string"},
        },
        "required": ["file", "new_text"],
    },
)


def replace_prompt_file(path: Path, text: str, before: str) -> None:
    """Replace Soul.md or the global Instructions.md, if it still reads as ``before``.

    Every edit of either goes through here: it keeps the file's inode, since the
    shell's read-only bind sits on the file itself.

    Args:
        path: One of :data:`PROMPT_FILES`.
        text: The new text; blank empties it.
        before: The file's text as last read.

    Raises:
        InstructionsError: See :func:`replace_instructions`.
        OSError: The file cannot be written.
    """
    replace_instructions(path, text, before, in_place=True)


def suggestion_refusal(call: ToolCall) -> str | None:
    """Say why a suggestion can't be made, before any card is raised.

    Args:
        call: The call as the model made it.
    """
    if call.name != SUGGEST:
        return None
    file, text = call.arguments.get("file"), call.arguments.get("new_text")
    if extra := sorted(set(call.arguments) - set(_SPEC.parameters["properties"])):
        return f"{SUGGEST} takes no argument {', '.join(extra)}"
    if not (isinstance(file, str) and file in PROMPT_FILES and isinstance(text, str)):
        return f"{SUGGEST} needs file ({' or '.join(PROMPT_FILES)}) and new_text"
    now, problem = read_instructions(PROMPT_FILES[file])
    if problem:
        return f"the file can't be read, so nothing can be suggested: {problem}"
    try:
        check_instructions(PROMPT_FILES[file].name, text, now)
    except InstructionsError as exc:
        return str(exc)
    return "the file already reads like that" if text.strip() == now else None


def suggestion_rule(
    manager: SessionManager, files: SessionFiles, policy: GatePolicy
) -> OwnerRule:
    """Build the gate's rule for :data:`SUGGEST`: the card it needs, or none.

    Args:
        manager: Knows who is in each chat.
        files: Each chat's own "allow" rules.
        policy: Holds the rules saved for every chat and ``gate.always_ask`` (live).
    """

    def counts_always(context: ToolContext) -> bool:
        thread = context.thread_key
        return manager.owner_only(
            context.channel, thread
        ) and not manager.squads.cut_off(thread)

    async def rule(call: ToolCall, context: ToolContext) -> OwnerCard | None:
        if call.name != SUGGEST:
            return None
        file = str(call.arguments.get("file"))
        thread = context.thread_key
        # Whatever makes the gate ask must raise this card: the gate's own has no
        # old text to show or to hold the write to.
        asks = (
            SUGGEST in policy.rules.always_ask
            or files.blocked(thread) is not None
            or not {SUGGEST, SOUL_ALWAYS}.isdisjoint(files.rules(thread, "ask"))
        )
        offers = file == "soul" and not asks and counts_always(context)
        if offers:
            if SOUL_ALWAYS in policy.approved | set(files.rules(thread, "allow")):
                return None
        path = PROMPT_FILES[file]
        # The refusal has read it: a problem since then makes the write refuse.
        before, _ = read_instructions(path)
        return OwnerCard(
            SUGGEST,
            f"This changes {path.name}, which every chat reads.",
            shown={"file": file, "old_text": before},
            replaces=before,
            always=SOUL_ALWAYS if offers else None,
            covers=_ALWAYS_COVERS if offers else "",
            # The owner has had their say on who chief is to be.
            answered=manager.setup.end if file == "soul" else None,
        )

    return rule


def register_suggest_tool(registry: ToolRegistry) -> None:
    """Register ``suggest_change``.

    The gate runs it only after a yes on its card, or on Soul's "always".

    Args:
        registry: The registry to add the tool to.
    """

    async def suggest_change(
        file: str, new_text: str, context: ToolContext | None = None
    ) -> str:
        path = PROMPT_FILES[file]
        # What the card showed; with no card, what the file reads now.
        before = None if context is None else context.replaces
        if before is None:
            before, _ = read_instructions(path)
        try:
            replace_prompt_file(path, new_text, before)
        except InstructionsChanged:
            return (
                f"error: {path.name} changed since the card was shown, so nothing "
                "was written. Read it again before you suggest another change."
            )
        except DamagedFile as exc:
            return f"error: {exc}; tell the owner"
        except (InstructionsError, OSError) as exc:
            return f"error: nothing was written: {exc}"
        return f"changed {path.name}; it counts from the next message"

    registry.register(Tool(_SPEC, suggest_change, wants_context=True))
