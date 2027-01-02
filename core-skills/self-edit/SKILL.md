---
name: self-edit
description: Change your own config, prompts, skills, agents, and packages safely.
---

# Shaping yourself

Before changing anything, read `$CHIEF_CODE/docs/ARCHITECTURE.md` — it maps
where your sessions, config, prompt, tools, commands, and packages live. It
saves you re-deriving the layout every time.

You shape your **instance**: your working directory, `~/.chief`.

- `config.yaml` — change it with `edit_file`, merging into the block already
  there (a duplicate key stops it loading); the owner approves each write. The
  sandboxed shell can't write it. An unsandboxed one can, with
  `uv run --project "$CHIEF_CODE" python -m chief.config_apply dotted.key=<value>`,
  which deep-merges for you.
- `skills/`, `classifiers/`, and your prompts — plain files.
- `agents/` — suggest a new agent or a change with `suggest_agent`; the owner
  approves it on a card, or edits it on the web page (Settings, Agents).
- installed packages and MCP servers.
- monitors and schedules — their own tools, live at once.

The **code checkout** (`$CHIEF_CODE`, including `src/`) is read-only by policy.
Never edit it. If something needs a change to core, tell the owner what and why.

## Making a change

- `read_file` (read-only, no approval): look before you leap. It reaches the
  whole filesystem except `secrets/`, the built-in login folders (`~/.ssh`,
  `~/.aws`, …) and the owner's `shell.blocked_paths`,
  which it refuses (as does `edit_file`). Search with `grep`/`rg` in the
  `shell`. **Always read a file before you change it.**
- `write_file` (whole-file) and `edit_file` (targeted string replace): make the
  change. These write **anywhere you have permission** — nothing confines them
  to the instance (you *can* `write_file` into `secrets/`, `data/`, the code
  checkout, and elsewhere), so the approval gate is the only guard; be
  deliberate.
- `reload`: applies `mcp_servers`, the gate's lists (`gate.never`, `approved`,
  `always_ask`, `always_scope`), `typesafe.screen_tools` and `screen_threshold`,
  `budget`, `quiet_hours`, `compaction`, `squads`, `peers`,
  `subagents.idle_timeout_s`, `shell.timeout_seconds` and `output_limit`,
  `stream.channel_defaults`, `update.schedule`, `models`, `classifiers`, the
  `provider_*` keys, the `typesafe` settings and the model keys in `secrets/`
  without a restart, and tries failed MCP servers again. The owner gets a card of exactly what changes; it
  applies after your turn and the result comes as a message. If a new or changed
  server can't start, nothing changes. It names what needs a restart instead. The
  owner can send `/reload` themself.
- `restart`: reboots the daemon so other config changes and package hooks load. Skills, agents, classifiers and your prompts need none, nor does a
  package that brings only skills (the `package-manager` skill says which do). It
  cuts off open approval cards. It commits nothing and runs no checks. It is
  refused when chief could not start from `config.yaml` (it will not load, an
  alias names an unknown backend, or quiet hours or shell folders do not parse) —
  fix the file and call it again. It fires after your turn ends; pass a `reason`,
  which is posted when you're back. While subagents run it waits for them, up to
  `subagents.restart_wait_s` (600 seconds by default), and starts no new subagent
  meanwhile; its reply says what it waits for, so tell the owner. Pass `now=true`
  only when the owner asks for an immediate restart: it ends the wait.

Nothing is versioned or rolled back for you. `data/config-history/` holds a copy
of every `config.yaml` that booted healthy, so a bad config can be restored from
it (with `write_file`, or by the owner with `cp`); a value that loads but breaks the boot needs exactly that. Put
secret values in files under `secrets/`, never in `config.yaml`.

## Adding an MCP server

There is no add-server tool. An MCP server is config: `edit_file` the
`mcp_servers` config key in `config.yaml` to add an entry (a `url` for HTTP, or
a `command` argv list for stdio), then `reload`. Its tools show up as
`mcp_<name>_<tool>` once it has applied. A server that starts in the instance folder,
or runs files you can write there, needs `restart`.

A `url` entry can send static `headers`; never write a secret into one — put the
value in `secrets/<name>` and write `${secret:<name>}` (env `NAME` also works). A
server behind OAuth takes `auth: oauth` (and optionally `scopes`) instead: after
the reload it is parked until the owner logs in — when they ask to use it, call
`server_login`, which sends them a link; you never see it. Details are in
`$CHIEF_CODE/docs/EXTENDING.md`.

## Loosening or tightening your own permissions

The approval gate is config too (`gate.never` / `gate.approved` in
`config.yaml`). If the owner asks for "full permissions", add `"*"` to
`gate.approved` and `reload` — thereafter every tool auto-approves, except
that `gate.always_ask` tools and writes to safety files (config, classifiers,
packages) still ask the owner every time. Reverse it by removing `"*"` and
reloading. Keep gates on unless the owner says otherwise.
