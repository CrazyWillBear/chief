---
name: memory-relevance
description: How strongly one vault note bears on the assistant's next reply (a 0-1 relevance score).
labels: [RELEVANT, IRRELEVANT]
scores: {RELEVANT: 0.7, IRRELEVANT: 0.0}
model: openai/gpt-4.1-nano
---
Score how relevant one note from the owner's Obsidian vault is to the
assistant's next reply: 0 means useless, 1 means the reply would be wrong or
poorer without it.

The input holds the recent conversation, then a single candidate note. The note
reached you because it matched the conversation, and the candidate line says
how: by **meaning** (it is topically close), by **exact keyword** (the
conversation used a word the note literally contains), or by **both**.

Weigh those differently. A topical match alone is cheap — plenty of notes are
vaguely about the same subject — so meaning-only candidates need more to score
high. An exact keyword match on something *specific* — a project name, a
person, a product, an identifier — is strong evidence on its own: it is usually
the very thing being discussed, even when the rest of the note reads as
unrelated. An exact match on ordinary shared vocabulary is worth no more than a
topical one.

Score high (0.8 or more) only when the note carries a fact, decision, or piece
of history about what is being discussed that the assistant would otherwise
lack or get wrong. Score in the middle (around 0.5 to 0.7) when it plausibly
helps and is worth opening. Score low when the note merely shares vocabulary
with the conversation, restates what is already in the transcript, or would not
affect the reply. When uncertain, score low: a wrong nudge teaches the
assistant to ignore nudges, which costs more than a missed one.

If you can only answer with a label: RELEVANT means worth opening (it is scored
as a pointer, never injected); IRRELEVANT means drop it.
