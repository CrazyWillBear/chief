# Installing obsidian-memory

`<pkg>` = this package's path as `chief-pkg list` prints it.

Gives chief a long-term memory backed by an **Obsidian vault**: heading-chunked
notes indexed into a single persistent SQLite store that holds both halves of
retrieval — FTS5 keyword search and model2vec vectors via sqlite-vec — a
wikilink graph for "related notes", and an **owner-gated ambient recall hook**
that quietly surfaces relevant notes every few owner turns. The package code already ships in core (the `chief_obsidian_memory`
subpackage under `<pkg>/src/`); this install pulls in its
Python dependencies, configures the vault, and turns the hook on.

## Read before installing — the trade-offs

State these to the owner and get an explicit yes; do not install silently.

- **Dependencies.** This adds `sqlite-vec`, `model2vec`, `obsidiantools` and
  `networkx` (and a ~30MB embedding model downloaded on first index). They enter
  the project as dependencies of the shipped subpackage. The owner accepts this.
- **One requirement that can fail.** The vector half is a loadable SQLite
  extension, and some Python builds are compiled without extension support.
  `install.sh` checks this first and aborts loudly, naming the interpreter,
  rather than installing something whose every search would raise. There is no
  fallback: if it aborts, use a different Python.
- **Owner-only by construction.** Ambient recall reads the owner's private
  vault, so the hook injects **nothing** on a non-owner turn (a monitor/cron
  `system` wake, a stranger). This is code-enforced, not policy. The one
  owner-granted exception is `obsidian_memory.ambient_threads`: a list of
  thread keys where a `system` wake may also recall. Strangers' own turns never
  do, even there. It lists *wake sessions*, not content sources: **every**
  monitor or schedule whose wake targets a listed thread gets recall, even when
  the text that triggered it came from another thread (a stranger's included),
  and that text becomes the recall query. There the session sees **pointers
  only** (path + heading): excerpts of note bodies and `pinned_notes` content
  are injected on owner turns alone, with no opt-in flag. Empty by default;
  list a thread only if you accept that for everything that wakes it.
- **The index lives outside the vault** (one `.db` file under
  `data/hooks/obsidian-memory/index/`),
  so indexing never writes into the notes. Recall is read-only unless the owner
  grants writable paths (below); capability follows that config.

## Steps

Gather the parameters through the interview (steps 1–6), add the dependencies
and config (steps 7–8), then build the first index and verify (steps 9–10).

1. **Vault mode.** Ask whether chief should use the owner's **existing** vault
   or **create a new one** for chief (which the owner can also open in
   Obsidian — a shared vault). Either way the answer is exactly **one** vault:
   the code indexes a single vault end-to-end (only the first `vault_paths`
   entry is used), so get one absolute path and never record a second.
2. **Sync.** Ask how the vault syncs across devices — **git** (default,
   recommended: versioned, diffable), **iCloud**, **Obsidian Sync**, or
   **none**. This is the owner's setup, not chief's; just record it so the skill
   can advise.
3. **Layout.** Read `<pkg>/docs/best-practices.md` with the
   owner and pick a note organization — PARA, Zettelkasten, MOC/atomic, or
   daily-notes. Fill in the gaps: which folders exist, where new notes go.
   Read that path exactly; do not write the file if it is missing.
4. **Index scope.** Confirm the include/exclude prefixes. The defaults exclude
   `.obsidian/`, `templates/`, and `attachments/`; add any private folders the
   owner does not want recalled. Entries are path prefixes; one containing
   `*`, `?` or `[` is a glob matched against the path and the file name. The
   defaults also skip backup files (`*.bak` and `*.bak.*`, so `ann.bak.md` goes
   but `foo.bakery.md` stays); an `exclude` you set replaces the default list, so
   repeat any default you still want. Backup files already in the index leave it
   on the next automatic sweep (the same one that drops deleted notes); with
   `auto_refresh: false` they leave only after `chief-memory reindex`.
5. **Writable paths.** Ask whether chief may *save* notes and, if so, into which
   vault-relative folder(s) (e.g. `inbox/`, `chief/`). Empty means **read-only**
   recall — chief recalls but never writes. Capability follows this config.
6. **Gate model.** Ask which model runs the ambient relevance gate — a scored
   (0-1) relevance judgement made once per candidate, several times per
   firing. The default is **`openai/gpt-4.1-nano`** (fast, cheap, via
   OpenRouter — the router sends any non-aliased model there). Recommend the
   default; a small model is right for a scored gate, and pinning it keeps the
   gate off the agent's big `default_classifier` model (which can route over a
   serializing proxy and blow the hook timeout). Record the owner's choice and
   pass it as `GATE_MODEL` in the next step.
7. **Add the Python dependencies (guarded self-edit).** With your file tools,
   add the subpackage to the project's runtime dependencies so the running
   daemon can import the hook, then sync:
   - Ensure the code checkout's `pyproject.toml` (two levels above `<pkg>`)
     depends on `chief-obsidian-memory` (it ships as an
     editable path source under `[tool.uv.sources]`). If it is only in the dev
     group, add it to `[project.dependencies]` so production runs load it.
   - Run `uv sync --project "$CHIEF_CODE"` with the `shell` tool to install the index stack.
8. **Write the config, deterministically.** Run
   `VAULT_PATH="<abs vault path>" WRITABLE_PATHS="<comma-sep dirs or empty>"
   GATE_MODEL="<model from step 6, or omit for the default>"
   bash <pkg>/install.sh` with the `shell` tool. It copies
   the skill and sets `obsidian_memory.vault_paths` + `.writable_paths` via
   `chief.config_apply`, seeds the `memory-relevance` classifier definition
   into `classifiers/` (never overwriting an existing one) with its `model:`
   pinned to `GATE_MODEL`, and records the install in `data/installed.yaml` via
   `chief.registry_apply`. It aborts before any of that if this Python cannot
   load `sqlite-vec` (see the trade-offs above). Tune
   `obsidian_memory.ambient_n` (recall cadence), `.top_k` (candidates fetched,
   and so gate calls per firing — half the slots are reserved for literal
   matches, so keep it even and at least 4),
   `.window` (transcript messages the gate sees; at most 50, `0` means 50),
   `.include`/`.exclude`, and `.injection_cap_tokens`, and the tiered-recall knobs below with
   `uv run --project "$CHIEF_CODE" python -m chief.config_apply obsidian_memory.<key>=<value>` if the
   owner wants non-defaults — never append blocks to config.yaml by hand.
   Tiered recall: the gate scores each candidate 0-1. `.inject_threshold`
   (default 0.8) and up injects a capped excerpt of the matched chunk
   (`.excerpt_tokens`, default 250); `.pointer_threshold` (default 0.5) up to
   that emits a `path :: heading` pointer; below drops it. The gate's input is
   bounded by fixed caps (500 characters per message, 1500 for the candidate).
   Excerpts appear on owner turns only, and only when the `memory-relevance`
   definition declares `scores:`.
   `.pinned_notes` (a list of vault-relative paths, default empty) injects
   those notes, capped at `.pinned_cap_tokens` (default 800, split evenly across
   the notes), on every **owner** turn, ahead of the recall block and
   regardless of `.ambient_n`; a missing file is skipped. Typical use: one "current
   activity" note kept fresh by the memory sweep (see the skill). Scores come
   from TypeSafe when a key is configured; without it the LLM fallback maps
   RELEVANT to the definition's `scores` value (0.7, a pointer), so bodies are
   only injected on TypeSafe scores.
   The gate's *prompt* is not config: edit `classifiers/memory-relevance.md`
   directly (and its `model:` line to change the gate model after install).
9. **Port an existing memory store (best-effort, if present).** If a `memory`
   (or similar markdown-notes) package is installed, offer to copy its notes
   into the vault so nothing is lost. The competing package stays installed and
   usable — do not remove or modify it; the owner picks which to keep. Skip this
   step entirely if no such package exists.
10. **Build and verify.** `restart` to bring the config, deps, and hook live.
   Then build the first index and confirm recall:
   - `uv run --project "$CHIEF_CODE" chief-memory reindex --vault "<abs vault path>"` — seeds the index
     and reports the chunk count. (The first run downloads the embedding model.)
     A one-time step: from here on every search sweeps first, so new, edited,
     and deleted notes are picked up automatically — `reindex` is recovery-only.
   - `uv run --project "$CHIEF_CODE" chief-memory search "<something in a note>" --vault "<path>"` —
     confirm the right note path comes back, tagged `[sem]`/`[kw]`/`[both]`.
   - `uv run --project "$CHIEF_CODE" chief-memory grep "<a rare proper noun in the vault>" --vault
     "<path>"` — confirm the literal half. This is the case semantic-only
     recall used to miss, so it is worth checking explicitly. In a very
     small vault, `search` and ambient recall ignore a literal match on a
     word found in half or more of the indexed sections (it scores as
     ordinary vocabulary); `grep` still shows it. That is expected.
   - `uv run --project "$CHIEF_CODE" chief-memory related "<topic>" --vault "<path>"` and
     `uv run --project "$CHIEF_CODE" chief-memory links "<note>" --vault "<path>"` — confirm the
     wikilink neighbourhood.
   - Text chief a few times as the owner; on the cadence turn it should surface
     a relevant note in its context. Nothing surfaces on a non-owner turn.

## Upgrading to tiered recall

`install.sh` never overwrites `classifiers/memory-relevance.md`, so an existing
install keeps the old yes/no prompt and has no `scores:` line. Copy the shipped
file over it (re-applying any owner edits and the `model:` line) or, at minimum,
add `scores: {RELEVANT: 0.7, IRRELEVANT: 0.0}` to its frontmatter. A definition
that declares no `scores:` is treated as not opted in to bodies: every
candidate at or above `pointer_threshold` becomes a pointer, even a TypeSafe 1.0.
Side effect: until the file is re-copied, recall is quieter (pointers, no
excerpts) than the new defaults suggest. Re-copy the skill
as well (same `cp` as below) for the memory-sweep section.

## Upgrading to the group-chat flag

Core now tells the hook whether a turn is in a known group chat
(`TurnContext.is_group`, set by the iMessage adapter, unknown/None elsewhere).
No config or file to re-copy. Behaviour change: in a group chat even an owner
turn gets pointers only, never note excerpts or `pinned_notes`, and the gate's
header says "group chat". Channels that cannot tell (None) behave as before.
iMessage already routes group messages away from the owner path, so this closes
the case defensively rather than changing today's iMessage behaviour.

## Upgrading from the chromadb release

A box that already had this package needs these steps after the core update
lands (run from the instance dir, `~/.chief`). The update re-syncs dependencies itself
(sqlite-vec in, chromadb out); everything below is what it does *not* touch.

1. **Re-copy the skill.** Updates refresh only core skills, so the installed
   copy still lacks the `grep`/`semantic` verbs and the provenance tags:

   ```
   cp <pkg>/skills/obsidian-memory/SKILL.md \
     skills/obsidian-memory/SKILL.md
   ```

2. **Merge the gate prompt by hand.** `install.sh` never overwrites
   `classifiers/memory-relevance.md` (the owner may have edited it), but the
   gate now receives `(matched by exact keyword)` and the old text still says
   every candidate "matched the conversation by vector similarity". See what
   differs with
   `diff classifiers/memory-relevance.md <pkg>/classifiers/memory-relevance.md`,
   then, keeping any owner edits elsewhere, replace this paragraph:

   ```
   The note already matched the conversation by vector similarity, so topical
   overlap alone is not enough — that is why it reached you.
   ```

   with these two:

   ```
   The note reached you because it matched the conversation, and the candidate line
   says how: by **meaning** (it is topically close), by **exact keyword** (the
   conversation used a word the note literally contains), or by **both**.

   Weigh those differently. A topical match alone is cheap — plenty of notes are
   vaguely about the same subject — so meaning-only candidates have to clear a
   higher bar. An exact keyword match on something *specific* — a project name, a
   person, a product, an identifier — is strong evidence on its own: it is usually
   the very thing being discussed, even when the rest of the note reads as
   unrelated. An exact match on ordinary shared vocabulary is worth no more than a
   topical one.
   ```

3. **Build the new index** so the first ambient firing does not pay for it:
   `uv run --project "$CHIEF_CODE" chief-memory reindex`. (Skipping this is safe: the first search
   builds it.)

4. **Optionally delete the old chromadb files.** The new store is its own
   `vault_<hash>.db`, so chroma's files beside it are never opened; they are
   only dead weight:

   ```
   rm -f data/hooks/obsidian-memory/index/chroma.sqlite3
   find data/hooks/obsidian-memory/index -mindepth 1 -maxdepth 1 -type d \
     -name '????????-????-????-????-????????????' -exec rm -r {} +
   ```

5. `restart`, so the skill list carries the new description. (The gate prompt
   is read on every call and needs nothing.)
