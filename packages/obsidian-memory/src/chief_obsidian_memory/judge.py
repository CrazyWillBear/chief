"""Ambient-recall relevance gate: one scored classifier call per candidate.

Survivors are tiered by the score: a strong match injects a capped excerpt of
the chunk, a plausible one a pointer, anything lower is dropped.

Deliberate shapes here:

- **Score, not yes/no.** Each candidate gets its own ``score`` call through the
  core classifier primitive (0-1, TypeSafe Noul first), run concurrently. A
  classifier that cannot answer drops that candidate rather than failing the
  turn: a missed nudge is recoverable, a raised recall hook is not.
- **Bodies only above the strong threshold, and only for the owner.** At
  ``inject_threshold`` and up the excerpt is injected, because the agent
  rarely opens a pointer; in ``[pointer_threshold, inject_threshold)`` the
  line is ``path :: heading`` and the agent opens the note itself if it wants it.
  Two things fold the strong tier into pointers: ``allow_bodies=False`` (a
  system wake on an ``ambient_threads`` thread, where the session must not see
  private note content) and a classifier definition that declares no ``scores``
  (an install whose old yes/no definition was never re-copied would otherwise
  turn a TypeSafe 1.0 into a body). The excerpt is capped
  (``excerpt_tokens``), the inject section gets at most two thirds of
  ``injection_cap_tokens`` so pointers are never crowded out, and the whole
  block is capped by ``injection_cap_tokens`` as a backstop.
- **Bounded payload.** The classifier input caps each transcript message, the
  candidate text and the message count (even for ``window: 0``), so one call is
  at most about 28k characters (roughly 7k tokens) however long the
  conversation or the note.

The candidates are already ranked upstream, so this does no re-ranking: the
gate only removes and tiers, and search order survives within each tier. Each
candidate is labelled with the half of the index that found it (meaning, exact
keyword, or both), because those are different kinds of evidence.
"""

import asyncio
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

from chief.classifiers import Classifier
from chief_obsidian_memory.clip import CHARS_PER_TOKEN, clip_chars, clip_tokens
from chief_obsidian_memory.config import MemorySettings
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


def format_transcript(
    messages: list[dict[str, object]], user_text: str, settings: MemorySettings
) -> str:
    """Render the recent messages plus the incoming turn as one bounded block.

    Args:
        messages: The thread's transcript messages.
        user_text: The incoming turn's text.
        settings: Supplies ``window`` (latest messages kept; 0 means the
            ``_MAX_MESSAGES`` ceiling, which also caps any larger value).

    Returns:
        The transcript text.
    """
    window = (
        min(settings.window, _MAX_MESSAGES) if settings.window > 0 else _MAX_MESSAGES
    )
    recent = messages[-window:]
    cap = _MESSAGE_CHARS
    lines = ["Conversation so far:"]
    lines += [
        f"{m.get('role', '?')}: {clip_chars(_text_of(m.get('content')), cap)}"
        for m in recent
    ]
    lines.append(f"user (incoming): {clip_chars(user_text, cap)}")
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
    scores = await asyncio.gather(
        *(_score(classifier, transcript, hit) for hit in candidates)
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


async def _score(classifier: Classifier, transcript: str, hit: "SearchHit") -> float:
    """Score one candidate; any failure drops it (0.0) without losing the rest."""
    try:
        return await classifier.score(CLASSIFIER_NAME, _payload(transcript, hit))
    except Exception:  # Deliberate boundary: one bad call must not cost the others.
        logger.exception("memory-relevance scoring failed for %s", hit.note_path)
        return 0.0


def _payload(transcript: str, hit: "SearchHit") -> str:
    """Build the classifier input: the transcript, then the bounded candidate."""
    # Transcript first, candidate last: every candidate in a run shares the
    # transcript prefix, so the provider can cache it across the concurrent calls.
    return (
        f"{transcript}\n\nCandidate note (matched by "
        f"{_MATCHED_BY.get(hit.source, hit.source)}):\n"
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
        # from the repo root it runs in.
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
    return content if isinstance(content, str) else str(content)
