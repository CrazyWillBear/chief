# DESIGN.md — chief, recoded

Target architecture for the greenfield rewrite ("chief-recode"). This replaces the
previous S0→M13 design entirely; the retired plan lives in git history.

## Vision

One general agent harness on an always-on box — Linux or macOS, no platform assumed.
Input channels are dumb pipes; capabilities are installable packages; the agent
configures — and *builds* — its own integrations. Nothing channel-specific is
hardcoded into the core. When the agent needs to watch a channel, it puts a monitor
on it; when it needs a new channel, it builds an adapter from a package skill.

macOS boxes (e.g. an always-on Mac mini) get a few extra defaults —
the iMessage adapter and the screening package it depends on; everything else Apple
comes as packages. Linux gets the same core, just without the macOS defaults.

## Principles

1. **Minimal core.** The core owns: the agent loop, sessions, the event bus,
   monitors/cron, squads, the gate, budget, audit, persistence, and a small adapter
   interface. Everything else — including memory — is a package.
2. **Channels are dumb pipes.** An adapter delivers inbound `Message`s and exposes
   `send`. No per-channel features in core — no watches, no admission state machines,
   no group-chat *policy*. An adapter reports a group message's conversation as its
   `thread_key` (identity, not a branch); which groups matter is a monitor.
3. **Behavior is policy, safety is code.** The tool gate (never/approve lists,
   approval cards) is code-enforced. Everything behavioral — how to treat strangers,
   group etiquette, when to escalate — is prompt/policy the agent applies.
4. **The agent configures and extends itself.** Through its instance (`~/.chief`):
   config, prompts, skills, subagents, classifiers, monitors, hooks, packages, MCP
   servers. Core code is read-only; `restart` loads changes.

## Language & stack

- **Python** (≥3.12, uv). The daemon is IO-bound; agent-written plugins
  demand a dynamic language, and LLMs write Python best. Compiled alternatives (Go,
  Nim, Rust) were rejected: the edit→recompile→restart cycle and weak LLM fluency
  fight an agent that extends itself.
- Same repo, replaces `src/chief` immediately. Name stays **chief**. Keep the
  installer story, STYLEGUIDE, and toolchain (`uv run pytest`, `ruff`, `mypy`).
- Fresh SQLite schema (no Alembic baggage carried over). Old tasks/contacts/watches
  start empty. The existing markdown memory dir imports into the memory package
  (below) once one is installed.

## Core

### Own harness (no vendor SDK)

The agent loop is ours, built on a provider seam:

- **LLM provider adapter** — one common interface (chat + tool calls + streaming);
  OpenRouter (any OpenAI-compatible endpoint) and the native Anthropic Messages API
  are the implementations today, chosen per backend; Google, Groq, etc. port in
  later. All chat model calls, including cheap judgments, go through it.
- **Tool loop + streaming** — model call → tool dispatch → results → loop until done;
  deltas stream out to the session's adapter.
- **Session persistence/resume** — conversation state survives daemon restart.
- **Context compaction** — auto-summarize long threads to stay in window.
- **MCP client (HTTP + stdio)** — speaks MCP to external servers: HTTP for remote
  servers, stdio for the wider ecosystem (the daemon spawns and supervises server
  child processes — lifecycle, restart on crash).
  In-process tools register through a small native tool interface.

### Sessions

Per-thread sessions, like today: each conversation thread gets its own session and a
serial turn queue; N threads run concurrently under a semaphore. Monitors wake their
own thread or spawn a fresh one.

**Sessions message each other** (PRD #308) through `send_msg(to, text, reply_to?)`:
a plain envelope (`id`, `from`, `to`, `reply_to?`, `text`), async, addressed by
`thread_key`, delivered in-daemon only. A busy receiver reads it at its next
tool-loop step; an idle one starts a turn. The receiver keeps its own authority —
the header only names the sender — and its output goes out on its own channel
(on the owner's own iMessage thread, only through `text_owner`). Uses:
delegate-and-report-back, cross-channel relay, long-lived specialist threads. A
per-pair rolling-window count warns both sides of a likely loop; nothing is refused.

### Model configuration

No preset roles. Config ships with exactly one key: `default: <model>`. The agent
extends it on its own — inventing roles ("compaction", "cheap-judgment", whatever it
finds useful) via self-config. It can switch its own model per task via a tool ("this
needs a bigger model"); the owner can override per-thread. The budget cap is set
during bootstrap on every platform — runaway spend is bounded before the agent makes
its first call.

### Skills, subagents, commands

- **Skills** use the public Anthropic SKILL.md convention (dir with SKILL.md
  frontmatter + body, optional scripts/resources) — models already know it, and
  existing open skills drop into chief-packages unmodified. Loading is **progressive
  disclosure**: the system prompt carries name + description one-liners only; the
  agent pulls a skill's full body via tool call when relevant.
- **Subagents: full registry.** Named agent definitions (standing instructions,
  permission groups and tools, optional model profile) live in the harness dir;
  packages can ship agents; the owner edits them on the web page, and the agent only
  suggests one, which the owner approves on a card. An agent may have permissions
  its chat lacks, with the owner's yes for each run. A spawn runs a detached
  sub-session (async by default; `wait=true` blocks) that is just another peer: it
  can `send_msg` its parent a question and only its parent, and the parent answers
  it the same way. It auto-finishes when a turn ends if it never messaged; once it
  has, it ends only via `finish(result)` or a 30-min idle timeout. Results, kills
  and timeouts reach the parent as messages. Its tool calls pass the gate on the
  parent's thread. Ephemeral: no thread row, not resumable across a restart.
- **Classifiers: internal categorical-label primitive.** Named definitions
  (frontmatter: name, description, labels, optional model; body: the classification
  prompt) live in the classifiers dir; the agent authors them in its instance
  exactly like subagents. A `classify` call maps text to exactly one declared
  label — case/whitespace tolerant, retrying twice more before raising. The model
  is the config's for that classifier → frontmatter → the `classifier` role → `jev` with a
  TypeSafe key, and a backup model steps in when it fails (docs/CONFIG.md). There is
  **no** agent-facing tool: it is an internal seam core services (e.g. monitors) call.
  `jev` is TypeSafe (typed Choice, raw httpx — not the Provider seam), a model name
  like any other. The same order
  backs the core **injection screen** on monitor events and external tool results
  (docs/SECURITY.md).
- **Owner commands.** A tiny core slash-command set (/tasks, /cancel, /model, …) is
  parsed before agent dispatch on every adapter — a deterministic escape hatch when a
  session is wedged or burning money. /skill-name invokes a skill directly; natural
  language works everywhere too.
- **MCP servers are config.** There is no add-server tool: the agent wires in a new
  server (url or command) by editing the `mcp_servers` config key, and the manager
  connects it on the next boot, with the same gate and audit trail as any config edit.
  A url server may carry static headers (secrets by `${secret:}` reference only) or sit
  behind OAuth: it parks until the owner logs in from chat, never blocking boot.

### Squads

A squad is a team of sessions with exactly one leader. The owner sees a member's chat
but cannot write to it; a member reaches only its own squad, and the leader's
messages to it count as instructions. Only the owner approves: a leader can escalate
a held call but never approve one. The squad lives in core because it sits in the
dispatcher and the gate. The `squads` skill teaches the agent to use it.

### Events + monitors + cron

- Adapters publish every inbound event to an **event bus**.
- A **monitor** is a subscription with a predicate that wakes the agent when it
  fires. Its tool exposes three forms: a **code/regex** match (cheap), an
  **instruction** (a yes/no judgment via the built-in wake-judge classifier), and a
  named **classifier** + fire label (fires when that classifier returns the label).
- **Cron/interval** schedules remain for time-based work (recurring errands,
  reminders, web checks), with quiet-hours deferral.
- The old "watches" feature is gone; the agent creates monitors on channels itself.

### Gate, budget, audit

- **Gate:** thin, code-enforced. NEVER/APPROVED lists, approval cards for the gray
  zone. On a web or iMessage thread a carded call returns at once and its outcome arrives later
  as a new turn; elsewhere it blocks for the answer.
  Cards render on the surface the session came from (web buttons, iMessage
  plain-text yes/no, CLI frames); first answer wins.
- **Budget:** OpenRouter dollars per cycle; warn/exhaust thresholds; downgrade-model
  behavior on exhaustion.
- **Audit:** append-only JSONL of every tool call and gate decision. Non-negotiable
  for debugging an agent that changes itself.

### Strangers

Unknown senders are logged (metadata only), never invoke the agent, never get a
reply. Visible in the web UI. Guest interaction is a later package/policy, not core.

## Adapters

Core owns a small adapter interface: deliver inbound `Message(channel, sender,
thread_key, text, attachments)`, expose `send(thread_key, text/file)`, publish to the
event bus. Reference adapters shipped in core:

- **Web UI** — chat, approval cards, monitors, squads. Static pages filled by plain
  JS over SSE, owner-password auth, in-process ASGI.
- **CLI/socket** — local control plane, always on.
- **iMessage** — shipped in core but **macOS-only**; its notify policy is configured
  by the BUILD-IMESSAGE package skill (below).

Every other channel (Discord, Telegram, Slack, …) is agent-built via a BUILD-\*
package.

## Packages

A separate public repo (**chief-packages**) the agent clones/pulls. Core ships the
pointer plus a few bundled defaults.

**Package =** a directory with:

- `manifest` — name, MCP servers to register, skills to link, config keys, secrets
  needed, **dependencies** (other packages).
- `INSTALL.md` — steps the agent follows for the messy real-world parts (the
  OAuth dance, brew install, macOS permission prompts).

**Two kinds:**

1. **Install packages** — wire up existing capability (Google MCP servers, browser,
   push notifications, injection screening, memory systems).
2. **BUILD-\* skills** — guide the agent to *write real code* (e.g. a new channel
   adapter) as a package in the instance, loaded by a `restart`.

**Dependency trees:** manifests declare dependencies; the **screening package**
(cheap-model injection screen on untrusted content) is a dependency of every
public-facing package — including iMessage, so it installs by default on macOS.

### Memory as a package

Core ships no memory system. A memory package brings its own tools (recall/save) and
prompt/skill instructions via the manifest — no special seam in core. First package:
today's markdown-files-plus-git store (the existing memory dir imports straight into
it). Alternatives (vector stores, DB-backed, hosted) can ship as competing packages;
the owner picks one at onboarding.

### BUILD-IMESSAGE (the archetype)

Helps the agent build/configure its own iMessage system. By default chief texts
only the owner — a third party's message is logged, never auto-answered, and no
monitor is created at install. When the owner asks chief to engage a specific
person or group, the skill has it build **one monitor scoped to that chat** (a
code predicate on the sender/thread, or an optional cheap-model "worth waking?"
screen), ideally in a fresh session so untrusted third-party context
stays isolated from the owner's own thread.

### Agent-built code trust

Code the agent builds ships as a package in the instance, with its own tests, and
never lands in `src/`. The daemon loads it on a `restart`; the gate and the audit
log apply to it like anything else.

## Configuring and extending itself

The agent shapes its instance: config, system prompt, skills, subagents,
classifiers, monitors, hooks, packages and MCP servers. Core code is read-only —
a change to core is the owner's, and reaches a box as a release. The agent reads
first with `read_file` and `grep` in the `shell` (package discovery is the
`chief-pkg` CLI run there too), then writes with `write_file` / `edit_file`. A
`restart` loads what needs a boot; it commits nothing, runs no checks, and is
refused if `config.yaml` fails to load. The audit log records everything. An agent
file needs the owner's review: the agent suggests it with `suggest_agent`, and
nothing is written before a yes on its card.

The default native tool set is deliberately small — `read_file`,
`write_file`, `edit_file`, `shell`, `restart`, `load_skill`, `session`,
`switch_model`, `text_owner`, `monitor`, `schedule`, `spawn_agent`,
`send_msg` — with the
create/list/delete verbs folded into one action argument on
`session`/`monitor`/`schedule`/`spawn_agent`. `send_msg` is a deliberate
exception to the folding rule: as a dedicated tool the model finds it far more
readily than a `session action=send` verb. There is no `self_edit` or `install_package`
tool: writing is `write_file`/`edit_file`, and package install is
document-driven through `shell`. Everything channel- or capability-specific
arrives as package-registered tools.

`text_owner` and `reply` are the channel-specific native tools: `text_owner` for the
owner's own threads, where it is the only way words reach the phone; `reply` for
iMessage chats with other people.

## Bootstrap & onboarding

`install.sh` brings up the daemon + web UI (always works, any platform). The first
conversation *is* onboarding: the agent introduces itself, offers packages, asks how
the owner would like it to be (and suggests a Soul from the answer), and when
the owner says "set up iMessage" it runs BUILD-IMESSAGE — walking the Full Disk
Access / Automation permission steps interactively (chief texts only the owner by
default; engaging anyone else is a later, owner-driven ask).
