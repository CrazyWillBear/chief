"""Ambient-recall relevance gate: one scored classifier call per candidate.

Survivors are tiered by the score: a strong match injects a capped excerpt of
the chunk, a plausible one a pointer, anything lower is dropped.

Deliberate shapes here:

- **Score, not yes/no.** Each candidate gets its own ``score`` call through the
  core classifier primitive, run concurrently: 0-1 from the classifier's
  configured model, graded when that is ``jev``, else mapped from its label. A
  classifier that cannot answer drops that candidate rather than failing the
  turn: a missed nudge is recoverable, a raised recall hook is not.
- **Bodies only above the strong threshold, and only for the owner.** At
  ``inject_threshold`` and up the excerpt is injected, because the agent
  rarely opens a pointer; in ``[pointer_threshold, inject_threshold)`` the
  line is ``path :: heading`` and the agent opens the note itself if it wants it.
  Two things fold the strong tier into pointers: ``allow_bodies=False`` (a
  system wake on an ``ambient_threads`` thread or any turn in a known group
  chat, where the session must not see
  private note content) and a classifier definition that declares no ``scores``
  (an install whose old yes/no definition was never re-copied would otherwise
  turn a TypeSafe 1.0 into a body). The excerpt is capped
  (``excerpt_tokens``), the inject section gets at most two thirds of
  ``injection_cap_tokens`` so pointers are never crowded out, and the whole
  block is capped by ``injection_cap_tokens`` as a backstop.
- **Bounded payload.** The classifier input caps each transcript message
  (500 chars), the incoming turn (2000), the candidate text and the message
  count (even for ``window: 0``), so one call is at most about 31k characters
  (roughly 8k tokens): 50 x ~515 transcript + 2k incoming + ~0.3k header +
  ~2.3k candidate, however long the conversation or the note.
- **Plain text only, with orientation.** The transcript keeps user/assistant
  text; tool calls and tool results are skipped (they are bulky and say little
  about what the conversation is about), list content contributes only its text
  parts. A header gives today's date, the thread kind and the sender, and each
  candidate carries its note title and last-modified date, so the scorer can
  judge recency and who is speaking.

The candidates are already ranked upstream, so this does no re-ranking: the
gate only removes and tiers, and search order survives within each tier. Each
candidate is labelled with the half of the index that found it (meaning, exact
keyword, or both), because those are different kinds of evidence.
"""

import asyncio
import logging
import math
import re
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from chief.classifiers import Classifier
from chief_obsidian_memory.clip import CHARS_PER_TOKEN, clip_chars, clip_tokens
from chief_obsidian_memory.config import WAKE_SENDERS, MemorySettings
from chief_obsidian_memory.retrieval import BOTH, KEYWORD, SEMANTIC

if TYPE_CHECKING:
    from chief_obsidian_memory.retrieval import SearchHit

logger = logging.getLogger(__name__)

# Seeded into the classifiers dir by the package install; editable by the owner.
CLASSIFIER_NAME = "memory-relevance"

# The inject section's share of the overall cap, so pointers always fit.
_INJECT_SHARE = 2 / 3
_HEADING_CHARS = 200
_PATH_CHARS = 300

# Payload bounds on one gate call (see the module docstring).
_MESSAGE_CHARS = 500
_INCOMING_CHARS = 2000
_TITLE_CHARS = 200
_TITLE_SCAN_BYTES = 4096
_H1 = re.compile(r"^# +(.+?)\s*$", re.MULTILINE)
_CANDIDATE_CHARS = 1500
_MAX_MESSAGES = 50

# How the candidate reached the gate, in words the prompt can reason about,
# keyed by the provenance tag retrieval stamps onto each hit.
_MATCHED_BY = {
    SEMANTIC: "meaning",
    KEYWORD: "exact keyword",
    BOTH: "meaning and exact keyword",
}

_INJECT_HEADER = (
    "Notes from the owner's Obsidian vault that strongly match this "
    "conversation (excerpts, possibly partial; open the path for the full note):"
)
_POINTER_HEADER = (
    "Possibly relevant notes in the owner's Obsidian vault. These are pointers, "
    "not content — each line is an absolute path; open one with your file tools "
    "(read_file) only if it would help:"
)


def turn_header(
    sender: str,
    thread_key: str,
    settings: MemorySettings,
    today: date | None = None,
    is_group: bool | None = None,
) -> str:
    """One orientation line: today's date, the kind of thread and who is speaking.

    ``is_group`` (from the channel, via ``TurnContext``) is authoritative when
    known: True is a group chat whoever speaks; False makes a stranger's thread
    a contact chat. When it is None (the channel cannot tell) a system wake on an
    ``ambient_threads`` thread is the group-chat case, and a stranger is labelled
    a contact chat as before.

    Args:
        sender: The incoming turn's origin.
        thread_key: The thread the turn lands in.
        settings: Supplies ``ambient_threads``.
        today: Override for tests; defaults to the local date.
        is_group: Whether the channel knows the chat is a group; None if not.

    Returns:
        The header line.
    """
    day = (today or date.today()).isoformat()
    if sender == "owner":
        kind = "group chat" if is_group else "owner chat"
        who = "owner"
    elif sender in WAKE_SENDERS:
        group = is_group or (
            is_group is None and thread_key in settings.ambient_threads
        )
        kind = "group chat (system wake)" if group else "system wake"
        who = "system (monitor/cron; the quoted text is from others)"
    else:
        kind = "group chat" if is_group else "contact chat"
        who = f"contact {clip_chars(sender, 80)}"
    return f"Today is {day}. Thread: {kind}. Incoming turn from: {who}."


def format_transcript(
    messages: list[dict[str, object]],
    user_text: str,
    settings: MemorySettings,
    header: str | None = None,
) -> str:
    """Render the recent plain-text messages plus the incoming turn as one block.

    Args:
        messages: The thread's transcript messages. Tool results, tool calls
            and messages with no text are skipped.
        user_text: The incoming turn's text.
        settings: Supplies ``window`` (latest messages kept; 0 means the
            ``_MAX_MESSAGES`` ceiling, which also caps any larger value).
        header: Optional orientation line (see :func:`turn_header`).

    Returns:
        The transcript text.
    """
    window = (
        min(settings.window, _MAX_MESSAGES) if settings.window > 0 else _MAX_MESSAGES
    )
    spoken = [
        (str(m["role"]), text)
        for m in messages
        if m.get("role") in ("user", "assistant")
        and (text := _text_of(m.get("content")))
    ]
    lines = [header] if header else []
    lines.append("Conversation so far:")
    lines += [
        f"{role}: {clip_chars(text, _MESSAGE_CHARS)}" for role, text in spoken[-window:]
    ]
    lines.append(f"user (incoming): {clip_chars(user_text, _INCOMING_CHARS)}")
    return "\n".join(lines)


async def run_judge(
    classifier: Classifier,
    transcript: str,
    candidates: "list[SearchHit]",
    settings: MemorySettings,
    vault: Path,
    *,
    allow_bodies: bool,
) -> str | None:
    """Score each candidate concurrently and build the tiered recall block.

    Args:
        classifier: Runs the ``memory-relevance`` classifier.
        transcript: The conversation text every candidate is judged against.
        candidates: Search hits, already ranked; the gate only removes.
        settings: Supplies the thresholds, excerpt size and the overall
            ``injection_cap_tokens`` backstop.
        vault: The vault root the paths resolve against, so each line names an
            absolute, directly-openable path.
        allow_bodies: True only on an owner turn. False folds the strong tier
            into pointers so no note content leaves the vault.

    Returns:
        The block, or None when no candidate reaches ``pointer_threshold``.
    """
    if not candidates:
        return None
    definition = classifier.definition(CLASSIFIER_NAME)
    declares_scores = definition is not None and bool(definition.scores)
    inject_at = (
        settings.inject_threshold if allow_bodies and declares_scores else math.inf
    )
    # A few small head reads (top_k notes, <=4 KB each): cheaper than a thread hop.
    metas = [note_meta(vault, h) for h in candidates]
    scores = await asyncio.gather(
        *(
            _score(classifier, transcript, hit, meta)
            for hit, meta in zip(candidates, metas, strict=True)
        )
    )
    strong = [h for h, s in zip(candidates, scores, strict=True) if s >= inject_at]
    weak = [
        h
        for h, s in zip(candidates, scores, strict=True)
        if settings.pointer_threshold <= s < inject_at
    ]
    if not strong and not weak:
        return None
    return _assemble(strong, weak, vault, settings)


async def _score(
    classifier: Classifier,
    transcript: str,
    hit: "SearchHit",
    meta: "NoteMeta | None" = None,
) -> float:
    """Score one candidate; any failure drops it (0.0) without losing the rest."""
    try:
        return await classifier.score(CLASSIFIER_NAME, _payload(transcript, hit, meta))
    except Exception:  # Deliberate boundary: one bad call must not cost the others.
        logger.exception("memory-relevance scoring failed for %s", hit.note_path)
        return 0.0


class NoteMeta(NamedTuple):
    """A candidate note's title and last-modified date (ISO), either may be empty."""

    title: str
    modified: str


def note_meta(vault: Path, hit: "SearchHit") -> NoteMeta:
    """Read a candidate's title (first H1, else file stem) and modified date.

    Never raises: an unreadable or vanished file just yields the stem and no date.
    """
    path = vault / hit.note_path
    title = Path(hit.note_path).stem
    modified = ""
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
        with path.open("rb") as handle:
            head = handle.read(_TITLE_SCAN_BYTES).decode("utf-8", "ignore")
        found = _H1.search(head)
        if found:
            title = found.group(1)
    except OSError:
        pass
    return NoteMeta(title, modified)


def _payload(transcript: str, hit: "SearchHit", meta: NoteMeta | None = None) -> str:
    """Build the classifier input: the transcript, then the bounded candidate."""
    # Transcript first, candidate last: every candidate in a run shares the
    # transcript prefix, so the provider can cache it across the concurrent calls.
    label = ""
    if meta is not None:
        label = f"Title: {clip_chars(meta.title, _TITLE_CHARS)}\n"
        if meta.modified:
            label += f"Last modified: {meta.modified}\n"
    return (
        f"{transcript}\n\nCandidate note (matched by "
        f"{_MATCHED_BY.get(hit.source, hit.source)}):\n{label}"
        f"{clip_chars(hit.note_path, _PATH_CHARS)} :: "
        f"{clip_chars(hit.heading, _HEADING_CHARS)}\n"
        f"{clip_chars(hit.text, _CANDIDATE_CHARS)}"
    )


def _assemble(
    strong: "list[SearchHit]",
    weak: "list[SearchHit]",
    vault: Path,
    settings: MemorySettings,
) -> str:
    cap = settings.injection_cap_tokens
    parts: list[str] = []
    if strong:
        inject = _INJECT_HEADER + "".join(_excerpt(h, vault, settings) for h in strong)
        parts.append(clip_tokens(inject, int(cap * _INJECT_SHARE)))
    if weak:
        # Absolute path, not the vault-relative one: the agent opens a pointer
        # with its file tools, and a bare `contacts/family.md` does not resolve
        # from the instance dir it runs in.
        lines = "\n".join(
            f"- {vault / h.note_path} :: {clip_chars(h.heading, _HEADING_CHARS)}"
            for h in weak
        )
        parts.append(f"{_POINTER_HEADER}\n{lines}")
    # The primary budget control is the per-excerpt and inject-share caps; this
    # catches a vault with pathological paths or headings.
    return clip_tokens("\n\n".join(parts), cap)


def _excerpt(hit: "SearchHit", vault: Path, settings: MemorySettings) -> str:
    body = clip_chars(hit.text.strip(), settings.excerpt_tokens * CHARS_PER_TOKEN)
    heading = clip_chars(hit.heading, _HEADING_CHARS)
    return f"\n\n- {vault / hit.note_path} :: {heading}\n{body}"


def _text_of(content: object) -> str:
    """Plain text of a message: a string as is, a list's text parts only."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            p["text"]
            for p in content
            if isinstance(p, dict)
            and p.get("type") == "text"
            and isinstance(p.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return ""
