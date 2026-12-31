# STYLEGUIDE.md

Code conventions for this repo. Follow these on every change. CLAUDE.md covers
workflow; this file covers how code is written.

## Naming & structure

- **Naming:** follow the conventions of the language and the surrounding code. Prefer
  descriptive names over abbreviations (`order_count`, not `ordc`). All names, comments,
  and docs in English.
- **Function length:** keep functions short (~50 lines). If one grows past that, extract a helper.
- **Files:** one clear job each. Split a file when it does more than one, never just for
  length: a piece you can only follow with the other file open belongs in that file.
- **File length:** past 600 lines, look for the second job and split there. If there is
  none, say why in a `# styleguide: file-length — <justification>` comment in the first
  5 lines. Tests are exempt. `tests/test_styleguide.py` enforces this in the done-check.
- **No import cycles between packages.** Each top-level unit under `src/chief/` (a
  package or a flat module) may import others only in one direction. Code that assembles
  the app from its parts lives in `chief/boot/`, which nothing but the entrypoint
  imports. A type two packages share goes in the lower one. `tests/test_styleguide.py`
  enforces this in the done-check.
- **Chief's own state** (what the daemon alone writes and reads back) goes in
  `state_dir(config.db_path)`, which the shell can't reach, with its name in
  `persistence/private_files.py` if an older release kept it elsewhere.
  `tests/boot/test_private_state_boot.py` enforces this.
- **No duplicated code.** Before writing something, look for an existing helper or
  pattern that does it and reuse or extend that. Near-duplicates get their shared
  part factored out, not copied.
- **Public means used outside its own file.** A function or method called only inside
  the module that defines it starts with `_`.
- **Self-documenting code:** prefer clear names and small functions over explanatory
  comments. Reach for a comment only when the code can't speak for itself.
- **Skill files are `SKILL.md`** — uppercase, always, in both the repo and every
  installed copy. The loader matches case-insensitively so a stray `skill.md` still
  works, but `SKILL.md` is the one written form; do not introduce a new case.

## Comments, docs & typing

- **Comments explain WHY, not WHAT.** Don't restate the code. Comment business rules,
  non-obvious decisions, and trade-offs — things a reader can't recover from the code alone.
- **Docstrings.** Public functions, classes, and modules get Google-style docstrings
  (`Args:` / `Returns:` / `Raises:`, only the sections that apply), enforced by ruff's
  `google` pydocstyle convention. Private (`_name`) functions get one or two lines in
  the imperative mood, or nothing when the signature says it all. Never restate the
  signature in prose.
- **A docstring describes the function, nothing else:** what it does and what a caller
  can rely on. A *why* that still constrains the code goes in a comment beside the line
  it explains. History — what broke, how it used to work — goes in the commit message.
- **Type your interfaces.** Annotate public signatures where the language supports it.
  Avoid escape hatches (`any`, untyped casts); if you must, justify it in a comment.
- **No dead code.** Remove unused functions, imports, variables, and commented-out blocks
  immediately. Version control is the backup.

## Error handling & robustness

- **Be specific, never swallow.** Catch the narrowest error that fits; never catch-all and
  hide it. Don't silently ignore a caught error — handle it, re-raise, or log with context.
- **Logging:** use the project's logger, not stray prints. Log errors with enough context
  to debug (what operation, what inputs, what failed).
- **Formatting:** `ruff format` owns layout (88 columns, 4-space indent); never
  hand-align. `uv run ruff format --check .` and `uv run ruff check .` are both in the
  done-check.

## Testing

- **Framework:** `pytest`. Run with `uv run pytest`.
- **Test-first:** new behavior starts with a failing test.
- **Cover new reusable logic** with tests.
- **Test both paths:** happy path *and* error conditions (bad input, raised errors, edge
  cases) — not just success.
- **Structure:** Arrange-Act-Assert. Mock external dependencies (network, filesystem,
  services) so tests are fast and deterministic.
- **The `engine` / `store` fixtures give each test its own sqlite *file*** on the
  production engine (NullPool). Do not "optimize" them back to StaticPool / `:memory:`:
  a pooled fixture shares ONE connection — and so one transaction — across concurrent
  sessions, letting a session read another's uncommitted rows and roll back another's
  write on close. That masked a real concurrency bug all the way into main (#134).
- **Sync on the write you assert, not on a proxy for it.** A turn commits its tail
  (spend, the transcript) *after* the reply reaches the IO, so waiting on the reply and
  then reading the DB is a race. Wait for the turn's coarse hub tick (`Ticks` in
  `tests/peers/test_peers.py` counts them) or the committed state it marks.
  Never paper over a race with a bare `sleep` — if a poll is load-bearing for
  correctness rather than for observing an async write, fix the code instead.

## Commits

- **One imperative sentence** saying what the change does, e.g. `Dedup iMessage stores
  on guid`. No `type(scope):` prefix, no trailing period, 72 characters or fewer.
- **A body only when the change is large.** History and the "why" behind a fix belong
  there, not in comments or docstrings.
- **Credit the human author only.** No agent co-author or "generated with" lines.
