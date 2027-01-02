# ARCHITECTURE — a map of yourself

This is the index: it names where each capability lives so you find the right
file instead of re-deriving the layout every time. Human contributors, Claude
Code sessions, and chief itself read the same map.

On a box the code checkout is read-only to chief by policy: chief shapes its
instance (`~/.chief`), and `restart`s for the changes that [need one](#restart).
**Read a file before you change it.**

Symbols are named rather than line-pinned throughout these docs, so they don't
rot as lines move; grep the symbol.

## Where to look

| Doc | Covers |
|---|---|
| [LIFECYCLE.md](./LIFECYCLE.md) | inbound message → bus → dispatch → session → turn → tool loop → reply |
| [SECURITY.md](./SECURITY.md) | trust model, the gate, approvals, strangers, audit, budget, locks |
| [SUBSYSTEMS.md](./SUBSYSTEMS.md) | web UI, monitors, classifiers, subagents, peer messaging, squads |
| [CONFIG.md](./CONFIG.md) | every config key, on-disk layout, the package registry |
| [EXTENDING.md](./EXTENDING.md) | recipes: tools, commands, packages, skills, hooks, MCP |
| [OPERATIONS.md](./OPERATIONS.md) | install, the service, releases + `chief update`, `chief-pkg` |
| [TESTING.md](./TESTING.md) | done-check, fixtures, the provider fake, meta-tests |

Working rules live in [`CLAUDE.md`](../CLAUDE.md); code conventions in
[`STYLEGUIDE.md`](../STYLEGUIDE.md); the rewrite's target design in
[`DESIGN.md`](../DESIGN.md).

## The shape of the thing

A minimal core — agent loop, sessions, events, gate, budget — plus installable
packages for everything else. Core runs natively on the host: no containers; the
database is made, and upgraded, at boot.

```
adapters ──→ Dispatcher ──→ Session ──→ agent loop ──→ tools ──→ reply
   │             │                          │            │
   │             └──→ EventBus ──→ monitors │            └──→ gate → approvals
   │                                        └──→ hooks (packages)
   └── imessage · socket/cli · web
```

Every inbound path converges on `Dispatcher.handle`, and every reply leaves
through the adapter named on the `Message` that started it (on the owner's own
iMessage threads only `text_owner` sends the agent's words; see LIFECYCLE.md §7).

## Where things live

- **Code vs instance** — the checkout holds only code. `config.yaml`,
  `secrets/`, `data/`, `skills/`, `agents/` and `classifiers/` live in the
  instance dir (`~/.chief`, or `CHIEF_HOME`), which every chief process moves
  into as it starts (`src/chief/home.py`); the relative paths below are under
  it. Layout: [CONFIG.md](./CONFIG.md#on-disk-layout).
- **Sessions / transcripts** — sqlite at `data/state/chief.db`. Schema (`SessionRow`,
  `MessageRow`) in `src/chief/persistence/models.py`, changed only with a numbered step
  in `persistence/steps.py`
  ([OPERATIONS.md](./OPERATIONS.md#database-upgrades)); every read/write op is a
  method on `MessageStore` in `src/chief/persistence/store.py` (its base
  classes: a chat's schedules in `persistence/chat_schedules.py`, unread mail in
  `persistence/mail.py`, the per-thread settings columns in
  `persistence/settings.py`). `SessionManager`
  (`src/chief/agent/manager.py`) wraps the store with a live-session cache.
  Agents read old messages through `src/chief/chat_history.py`, asked by the
  `chat-history` skill's script over the shell's line (`tools/shell/line.py`).
  Per-thread files live in `data/sessions/<percent-encoded thread>/` (capitals escaped too, so case-only differences stay distinct on macOS; a symlinked folder is never followed, and removal unlinks the link): `Settings.yaml` holds the thread's settings, and `Instructions.md` holds the session's own instructions (see the per-turn message below); every new thread's file is seeded at creation (from the template in `core-sessions/imessage/` for an iMessage thread, empty otherwise; only new threads are seeded)
  (`src/chief/persistence/session_files.py`); threads with no override follow the
  manager's live default. The directory follows its thread: `/clear` keeps it,
  deleting the thread removes it, and boot sweeps out any with no session row.
  A stored assistant message may carry a display-only `reasoning` key (the
  model's thinking, shown in the web UI). A stored user or tool message
  carries a `stamp` key beside its raw `content`:
  `[YYYY-MM-DD HH:MM:SS TZ, UTC±HH:MM]` in the host's zone, formatted once
  when the message *arrived*; `src/chief/agent/timestamps.py` builds every such
  message. A user message built more than `BACKLOG_SECONDS` (60s) after it
  arrived — an iMessage backlog polled after downtime, a turn queued behind a
  long one — adds `; read HH:MM:SS` inside the brackets (its date and/or
  `TZ, UTC±HH:MM` only when they differ from the first time), so the model has
  a "now" apart from the send time: the message's relative times ("in an hour")
  still count from the first time, but nothing is scheduled before the newest
  time in any stamp. The web history and anything else
  that reads `content` therefore sees what was said. **Anything that sends stored messages to a model must
  pass them through `provider.base.for_model()`**: it strips `reasoning` and is
  the one place a stamp is prefixed onto `content`, which keeps each message
  byte-identical across calls (prompt caching).
- **Model calls** — `src/chief/provider/`: `factory.py` builds the backends
  (`openrouter.py`, `anthropic.py`, routed by `router.py`) and wraps them in
  `sampling.py`, the policy every call goes through: it picks the reasoning
  effort and temperature a call sends, and when a provider refuses one it
  retries without it and turns it off in `config.yaml`.
- **Config keys** — `src/chief/config/` (`schema.py` holds the `Config`
  dataclass, `load.py` the loader, `write.py` the comment-keeping writer; the
  public surface re-exports from `chief.config`). Add
  a key here: its default is written once, on the dataclass, and `load_config`
  validates what `config.yaml` sets against it (see [CONFIG.md](./CONFIG.md)).
  `mcp_servers` in particular is a runtime value read straight from `config.yaml`.
- **System prompt** — the boot-static base is `src/chief/agent/prompt.py`
  (`DEFAULT_SYSTEM_PROMPT`); `boot_prompt` there appends the
  host's own notes after it — the stamp explanation (`STAMP_NOTE`, defined
  beside `stamp()` in `timestamps.py`; it says what the sent and read times
  mean, that a message's relative times count from the sent time, that the
  newest time in any stamp approximates now, and that nothing is scheduled
  before it), the shell line and the pending note. To change how chief
  behaves, edit `data/memory/Instructions.md` (read fresh every turn; the
  agent changes it, and Soul, only through `suggest_change`, SECURITY.md); a
  leftover `data/system.md` is ignored with a boot warning. A subagent's
  `PREAMBLE` carries `STAMP_NOTE` too; its system message is that preamble,
  the global `<instructions>` section, then its definition prompt, and never Soul or session instructions
  (`SubagentPool.spawn`). The *per-turn* message is assembled fresh each turn by
  `Session._assemble_system` and `system_sections` (`agent/prompt.py`): the
  base, how the session reaches the owner (`agent/reach.py`), and, for a session in a
  squad, its `<squad>` section, and for one with or acting as a proxy, its `<proxy>`
  section, then `<soul>` (`data/memory/Soul.md`), `<instructions>`
  (`data/memory/Instructions.md`), `<squad_instructions>` (only for a squad's leader and members: the squad's `Instructions.md`, in `squads/<folder>/`, beside `data/squads/`), `<session_instructions>` (the thread's own
  `data/sessions/<thread>/Instructions.md`) and `<skills>` (the skills index, read
  from the shared `SkillLibrary` cache), in that order, so a session's text wins a
  conflict with the global text. The base also names that session file's path,
  even before the file exists. The session file is capped at 8000 chars: a longer
  one is cut and ends with `[truncated: this file is N chars; only the first 8000
  are shown]`, and the owner is told once. An agent file-tool write to it (or to
  the thread's `Settings.yaml`) is on the safety floor: always an owner-only
  card; `housekeeping` does not cover `data/sessions/`. Each section is a
  one-line intro and a tagged body, rendered by `render_section`; an empty or
  missing file or index gives no section. Hook output is never in it: `pre_turn`
  and (on a thread's first turn of each process) `session_start` blocks ride as
  user-role messages just before the user's (`assemble_hook_messages`), saved
  into the transcript or recomputed each turn by each hook's `preserve_message`
  flag. Section bodies have the section and block tags entity-escaped
  (`neutralize_tags`), so a file cannot close or forge a section; `for_model`
  escapes the same tags in every non-owner user message. **It is never
  persisted**, so prompt, soul, instructions, session instructions and package
  edits apply to existing threads on the next turn. `ONBOARDING_SUFFIX`
  (introduce yourself, offer packages, ask how to be and suggest a Soul from the
  answer) is not part of that base. The boot that makes the database leaves a
  marker in the state dir (`src/chief/agent/first_setup.py`). The first chat the
  owner writes in alone claims it, squad members aside, and the text is added to
  the owner's own turns there. Setup ends, and the marker goes, on an answer to a
  Soul card, a Soul saved in Settings, a clear or delete of that chat, or the
  owner's fifth message in it.
- **Compaction** — the limit (`Limit`: the chat's own, else the default, set as tokens or a share of the window) and `Compactor` are `src/chief/agent/compaction.py`, and `/autocompact` (`src/chief/autocompact_command.py`) sets it;
  what the compacted transcript keeps (a tail of chat messages, with long tool
  output trimmed) is `compaction_keep.py`; the note the thread's own model
  writes under a token cap, and its retry ladder, is `compaction_note.py`,
  prompted from `prompts/compaction.md` (read fresh each time). A subagent's
  run goes through the same `Compactor` from `subagents/compaction.py`. **Idle
  compaction** is `src/chief/agent/idle_compact.py` — a loop started beside
  cron that compacts a thread once after it sits idle; the timer is three
  columns on the session row, and `/idle-compact` (`src/chief/idle_commands.py`)
  sets it. A shortening keeps the folded rows as `only_for = 'page'` in the store
  instead of deleting them; the page loads them a step at a time through
  `web/static/older.js`, above a line that opens to the note. A kept message that was
  trimmed is stored twice: in full for the page, then the copy the model reads
  (`only_for = 'model'`).
- **Agent-loop hooks** — `src/chief/hooks/`: `registry.py` (the store),
  `runner.py` (timeout-bounded execution, `<hook>` rendering),
  `context.py` (`HookContext` and the per-turn `TurnContext`), `loader.py` (the
  boot importer), `posttool.py` (the post_tool screen: annotate or veto a tool
  result before the model reads it), `pretool.py` (the pre_tool seam: a
  package decides a gated call before its card; `GatedTools` calls it),
  `scope.py` (a package reads what an "always" rule is for),
  `../boot/hooks.py` (the registry assembly `build_app` calls). A package opts
  in with a `hooks:` block in its manifest. **Only `Session._one_turn` fires the
  turn hooks — subagents never do;** `post_tool` and `pre_tool` run on subagent
  calls too, as they ride the tool loop and the gate.
- **Skills** — one directory per skill under `skills/`, each a `SKILL.md`.
  Loader/validator: `src/chief/skills.py`. The prompt carries only one-liners;
  `load_skill` pulls a full body. One `SkillsPoller` task stats
  `skills/*/SKILL.md` about every 5 s and rebuilds the cached index only when a
  file was added, edited or removed (size and mtime), so no restart is needed.
  `skills/` is **instance data** —
  chief edits its own copies. Tracked sources are `core-skills/` (core's own,
  seeded on boot when missing or an unedited older version) and
  `packages/*/skills/`. A core skill listed in `_RETIRED` (`src/chief/instance_seed.py`) is
  removed if unedited, else kept and reported to the owner once; any other core
  skill no longer shipped stays installed.
- **Native tools** — registry and dispatch in `src/chief/tools/registry.py`
  (re-exported from `src/chief/tools/`). The default set is assembled by
  `register_native_tools` in `src/chief/boot/tools.py` and wired at boot in
  `src/chief/boot/app.py`. Each tool's spec + handler lives with its feature
  (`src/chief/monitors/tools.py`, `src/chief/agent/session_tools.py`); the
  featureless file tools are `src/chief/tools/files.py`. Peer messaging
  (`send_msg`) is `src/chief/peers/`; async subagents (`spawn_agent`) are
  `src/chief/subagents/` (`pool.py`,
  `run.py`, `drive.py`), wired by `src/chief/boot/peers.py`. The host `shell` tool
  is `src/chief/tools/shell/service.py` over `src/chief/tools/shell/host.py`;
  which calls need network is
  `src/chief/tools/shell/network.py`.
- **Owner slash commands** — `CommandSet` in `src/chief/commands.py` (`/help`,
  `/clear`, `/prune`, `/model <profile or model>` (`/model default` clears the override),
  `/model-global <profile or model>` (the default profile), `/effort`,
  `/effort-global <level>` (the default profile's effort),
  `/compact`, `/idle-compact`, `/autocompact`, `/context`, `/stop`, `/tasks`, `/cancel <id>`, `/rollback`, `/approvals`,
  `/squad`, `/proxy`, `/session`, …). These run *before* a turn. Commands that take
  words (`/squad`, `/proxy`, `/session`) parse them with `src/chief/verbs.py`.
  The default profile is read and saved in `src/chief/model_settings.py`, which the
  Settings page's Profiles section shares. Which model, effort and limit a chat runs
  on is answered by `src/chief/agent/model_defaults.py` alone.
- **Squads** — teams of sessions led by one: `src/chief/squads/` (`service.py` holds
  every membership rule with `creation.py`, `proxies.py` who speaks to the owner for
  whom, `view.py` who may type to, message or wipe a member, `command.py` is `/squad`
  and `/proxy`, `session_command.py` is `/session`, `tools.py` is the `squad` agent
  tool, schema in `tool_spec.py`, cards in `cards.py`, `report.py` for `members`,
  `worktrees.py` and `repo_git.py` for each session's git worktree; `board.py` is the
  group chat, `mentions.py` whom a post names, `group_text.py` how posts read in a
  transcript, `board_tool.py` its `group_chat` tool, `shared.py` the shared folder, `instructions.py` a squad's `Instructions.md`, kept beside it),
  rows in `src/chief/persistence/squads.py`, `board.py`, `worktrees.py` and `tasks.py`.
  The task board is `tasks.py` (`TaskBoard`), `task_rules.py`, `task_notes.py`,
  `task_text.py`, `task_tool.py` (the `squad_task` tool), `task_command.py`
  (`/squad tasks`) and
  `stall.py` (the leader's reminder). Temporary sessions: `temporary.py` adds one,
  `finishing.py` and `finish_tool.py` end it, `cleanup.py` deletes its chat a week
  later; rows in `persistence/finished.py`. Wired by `src/chief/boot/squads.py`; sidebar
  routes in `src/chief/web/squad_routes.py`, the squad page's read and writes in
  `src/chief/web/squad_page_routes.py`, its UI in
  `src/chief/web/static/squad_page.js`, `squad_page_tasks.js`, `squad_page_board.js` (its
  group chat) and `squad_mentions.js` (its message box; pure helpers in `squad_page_pure.js`). See
  [SUBSYSTEMS.md](./SUBSYSTEMS.md#squads--srcchiefsquads). The `squads` skill
  (`core-skills/squads/SKILL.md`) teaches agents to use it; `tests/squads/test_skill.py`
  checks the names it uses against the live specs.
- **Chats with others** — `src/chief/chats/`: `setup.py` holds the steps of the
  `chat_setup` tool and their undo, `card.py` its one card, `tool.py` the tool,
  `channel.py` what a messaging channel supplies. iMessage's side is
  `src/chief/imessage_chats.py`, outside it. Wired by `src/chief/boot/chats.py`. See
  [SUBSYSTEMS.md](./SUBSYSTEMS.md#chats-with-others--srcchiefchats).
- **Settings page** — `src/chief/web/static/permission_groups.js` (pure helpers in
  `permission_groups_pure.js`) is the page, its side menu and its Permission groups section, and
  `profiles.js` (with `profiles_pure.js`) its Profiles section, over
  `src/chief/web/profile_routes.py`. `prompt_files.js` is its Personality & instructions
  section (Soul.md and the global Instructions.md), over
  `src/chief/web/prompt_file_routes.py`. The groups go over
  `src/chief/web/permission_group_routes.py`; the rules are in
  `src/chief/web/permission_groups.py`. What a chat is offered is decided in
  `src/chief/agent/tool_sets.py`, never there. `agents.js` is its Agents section, over
  `src/chief/web/agent_routes.py`, which writes `agents/<name>.md` through
  `src/chief/subagents/definition.py`. The Accessibility section is
  `accessibility.js` over `src/chief/web/accessibility.py`
  ([SUBSYSTEMS.md](./SUBSYSTEMS.md#accessibility-settings)).
- **Instance history** — `src/chief/instance_git.py` commits the instance per
  turn (`Session`'s `on_turn_end`); `src/chief/instance_tools.py` is `/rollback`
  and the `rollback` tool; `src/chief/instance_repo.py` lists what history never
  holds or restores, and vets `.git` at boot. Its git runs in the shell's
  sandbox (`GitBox`, `tools/shell/sandbox.py`).
- **Programs the daemon runs** — by bare name only through `src/chief/safebin.py`
  (never from a dir the shell can write; boot refuses to start without a safe git).
- **Packages** — bundled under `packages/`, cloned under `data/packages/`; loader
  is `src/chief/pkg/loader.py`. Discover with `chief-pkg` (`src/chief/pkg/cli.py`).
  Install/uninstall are **document-driven** — follow the package's `INSTALL.md`
  with your file tools, record installs in `data/installed.yaml` (a sandboxed
  shell can't run `chief.registry_apply`), then `restart` if the package
  [needs one](#restart).
- **Chief's own account and service** — `src/chief/install/`: `account.py`
  (the pure, pinned plan), `account_ask.py` + `account_setup.py`
  (ask, show, run), `identity.py` (which account may be chief's, and the boot refusal),
  `record.py` (the installer's sealed record of it, which uninstall goes by),
  `session.py` (a Mac's desktop login), `window.py` (the window to that desktop at the
  owner's login), `browser.py` (Chrome and its virtual screen),
  `service.py` + `units.py` (systemd, launchd), `src/chief/handover.py` +
  `src/chief/restart/give_way.py` (how a Mac's two jobs take turns), `command.sh` (the `chief`
  command, root's) + `launcher.sh` (what it runs as chief), `old_install.py` (what a
  chief that ran as the owner left), `posture.py` (the boot check, surfaced by `chief status` and
  `web/status_routes.py`).
- **Updating yourself** — `src/chief/install/`: `releases.py` (version + tag
  resolution), `checkout.py` (the git operations), `update.py` (switch to the
  source's newest tag), `update_tool.py` (the `update` tool: that plus the
  wait for subagents and the restart), `update_guard.py` (revert a release that fails to boot).
  `scripts/release.py` cuts the releases. Judgment lives in the `self-update` skill.
- **Boot wiring** — `src/chief/boot/app.py` (`build_app`, the table of contents) with
  infrastructure phases in `src/chief/boot/wiring.py` (MCP's in
  `src/chief/boot/mcp.py`). The entrypoint
  (`src/chief/entrypoint.py`) takes a single-instance `flock` before `build_app`
  so a stray second daemon can't double-poll `chat.db` and double-answer.

## Restart

`src/chief/restart/` is the plain reboot:

- `tool.py` — the `restart` tool. It refuses when chief could not start from the
  live `config.yaml` (`src/chief/startcheck.py` builds the same provider, quiet
  hours and shell folders a start would), records the call in the audit log, and
  asks for the exec. No commit, no checks.
- `controller.py` holds the request and fires the deferred exec. With subagents
  running, a request waits for them, up to `subagents.restart_wait_s`, while turns
  are still admitted; `SubagentPool.spawn` refuses new subagents meanwhile
  (`holds_spawns`). `now` ends the wait. `App.begin_stop` cancels it, so a shutdown
  never execs; the boot revert (`update_guard`) never waits. Every exec waits for an
  update still moving the code, so a restart due meanwhile holds new turns until it ends.
  A desktop handover first checks the config (`startable`), as a restart that waited does.
  A handover's wait ends when its desktop closes (`withdraw`), unless a restart or an
  update joined it. The `update` tool looks for a newer release first; with one, it waits
  the same way (`wait_to_update`) before anything on disk moves, then installs and
  restarts without a second wait, so the old code hardly runs on the new files. The
  outcome is saved as mail to the chat that asked, read after the restart.
- `inflight.py` / `resume.py` record the messages chief holds and replay or wake
  the ones a process death killed.
- `notice.py` records the thread that asked, so the rebooted daemon reports
  "restart success" back to the right place.

**When one is needed.** Python does not reload live imports, and config is read at
boot, so a package with hooks, an MCP server, gate entries or other config, or one
named in `typesafe.screen_tools`, waits for a `restart` at install and removal. A
package that brings only skills needs none: `SkillsPoller` picks its skills up.
Agents, classifiers and the owner's prompt files are read from disk as they are
used. A needless restart cuts off open approval cards, and running subagents too once
it has waited `subagents.restart_wait_s` for them.

**The exec fires at the outermost boundary** — the dispatcher for socket/web, the
iMessage worker after the cursor is durable — never inside `Session.run_turn`
where the reply is still unsent. New turns are held while in-flight ones drain,
bounded by a timeout, then the MCP servers and shells are ended (with what runs in
them), then `os.execv`. The exec keeps the process and so any child still running;
the new chief collects each of those as it ends (`collect_leftovers`).

Nothing is rolled back. A boot that fails stays failed under the service manager
until someone fixes it; `data/config-history/` holds healthy-boot copies of
`config.yaml` to restore by hand.

## Definition of done

```
uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .
```

Production files do **one job each**; over 600 lines CI wants a justification. See
[TESTING.md](./TESTING.md) for the meta-tests that guard this doc set itself.
