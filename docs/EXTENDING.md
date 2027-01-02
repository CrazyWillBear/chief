# EXTENDING — recipes

Each recipe names the files to touch, the pattern to mirror, and the test to add.
Every one ends the same way: run the done-check.

```
uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .
```

Two repo-wide constraints that shape every recipe:

- **One job per production file, and at most 600 lines — CI-enforced** by
  `tests/test_styleguide.py`. Don't split for length alone; exceed it with a
  `# styleguide: file-length — <justification>` comment in the first 5 lines.
- **Tool handlers return error strings; they never raise.**

## Add a native tool

1. Write the `ToolSpec` + async handler in a `register_<name>_tools(registry, ...)`
   function. **Mirror `src/chief/monitors/tools.py`** — one tool, an `action`
   enum, per-action inner coroutines, validation returning error *strings*.
2. Call it from `register_native_tools` in `src/chief/boot/tools.py`, passing
   deps through from `build_app`.
3. Set `wants_context=True` if the handler needs `thread_key` / `channel`.
4. Add an integration test that dispatches a **real `ToolCall` through a real
   `ToolRegistry`** (see `tests/agent/test_session_tools.py`).

**`read_only=True` is a security decision**, not a convenience flag — it means the
gate auto-approves without asking. It means "a pure read: no filesystem write, no
network, no state, no send." Only four tools set it today. When in doubt, leave
it False and let the gate ask.

## Add an owner slash command

Add a handler method to `CommandSet` in `src/chief/commands.py` and register it in
the `_commands` map.

Commands run **before** the turn, which makes this the safe place to mutate the
thread you are in — unlike the `session` tool, whose delete/clear refuse its own thread.
The thread may not be a chat yet, and a chat being made starts with empty files, so
save its settings through `SessionManager`, which makes it first (`set_model`).

A handler returning `str` sends deterministically and ends there. Returning a
`Message` **rewrites the turn** (this is how skill invocation works). Returning
`None` means "not a command."

## Add a store or session op

Add the method to `MessageStore` (`src/chief/persistence/store.py`), then expose
it through `SessionManager` (`src/chief/agent/manager.py`) if a tool or command
needs it. Touch `src/chief/persistence/models.py` only for a schema change —
and every one needs a numbered step in `persistence/steps.py`
(see [OPERATIONS.md](./OPERATIONS.md#database-upgrades)).

If the op deletes or clears session state, route it through `SessionManager._wipe`
rather than writing to the store directly. `_wipe` holds the session lock across
the store write to close a TOCTOU, and empties the loaded `Session` too — a DB wipe
alone is cosmetic while it still holds the old history.

## Add an MCP server

**There is no tool for this — it is config.** `edit_file` the `mcp_servers` key in
`config.yaml` (a `url` for HTTP, or a `command` argv list for stdio), then
`reload` (or `/reload`; [OPERATIONS.md](./OPERATIONS.md) says what it applies).

It connects and its tools appear as `mcp_<name>_<tool>`. A server
that fails to start is logged and skipped — a dead sidecar must not keep the whole
daemon down. Reconnects re-register tools with `replace=True`.

Optional per-server keys: `env` and `cwd` (stdio only; the environment is opt-in, and
[CONFIG.md](./CONFIG.md) says where a server without `cwd` starts),
`timeout` (connect wait, seconds), and `session_context: true`, which sends each
tool call's calling session as `_meta` `chief/thread` + `chief/channel` — for a
server that keeps per-session state (the playwright package's one-tab-per-session
browser). A subagent's calls carry the session that spawned it. It is off by
default because thread keys are often phone numbers; only turn it on for a
server you trust with them. An opted-in server's tools cannot take an argument
named `context` (chief's context replaces it; registration logs a warning).
`needs_desktop: true` is for a server that opens windows: on a Mac it is not started
while chief's desktop is closed, and calls to its tools say so.

Any server can trim what it registers with `include_tools` / `exclude_tools`:
lists of fnmatch globs (case-sensitive) over the server's own tool names
(`get_portfolio`, not `mcp_robinhood_get_portfolio`). A tool registers only if it
matches an include (no `include_tools` = every tool) and no exclude. Every
registered tool's spec rides on every model call, so a 95-tool server costs
tens of thousands of prompt tokens. Filter to the tools chief actually uses. A
glob that matches no tool logs a warning (a typo would otherwise silently drop
a tool), and a malformed list skips the server like any other bad key.

**Giving one session a big server (`opt_in`).** `include_tools` trims a server
for *every* session. To give one session a large server without every other
session paying for its specs, mark it `opt_in: true`:

```yaml
mcp_servers:
  big:
    command: [big-mcp]
    opt_in: true   # hidden from every session until it is given to one
```

The owner gives it to a chat with a permission group that names the server, such as
`allow: ["server:big"]` ([CONFIG.md](./CONFIG.md), "Permission groups"); `"*"` and `mcp_*`
don't count as naming it. A session can also ask for it. The two halves live in different
places on purpose:

- **`config.yaml` says the server is hidden by default.** An `opt_in` server
  still connects once at boot like any other; its tools just aren't shown to,
  or callable by, a session that hasn't enabled them (a call by name returns an
  error saying so).
- **Each session's `Settings.yaml` says which threads see it.** A session enables tools with
  `session action=mcp mcp=["mcp_big_*"]`, globs over the *full* registered names
  (`mcp_big_search`, not `search`). `thread_key` defaults to the calling thread,
  so a session can ask for itself or for another. Each change raises an owner approval
  card, and shows nothing the thread's permission groups or Off switches leave out: the
  answer names those tools. The card says which tools it newly offers and whether other
  people are in the chat; so that it can, a pattern in a new
  list starts with one server's `mcp_<server>_`, and may use `*` but not `[` or `?`.
  `mcp=[]` hides them again; leaving `mcp` out reports the current list.
  It takes effect on that thread's next model call, with no restart, and
  survives restarts. A subagent sees what the session that spawned it sees.
  The list is kept in the thread's `data/sessions/<thread>/Settings.yaml` under
  `mcp: {shown: [...]}`. The session reads the lists when it is created, on the
  thread's first turn after a start, so a hand edit made before that turn counts at
  once, and a later one after a restart or `/clear`. A malformed `mcp` block gives no
  globs for either list, and the owner is told once. The daemon rereads the file
  when its mtime or size changes, so a later change to that thread's settings
  keeps a hand edit rather than overwrite it.

`include_tools` / `exclude_tools` still apply first: a session can only see an
`opt_in` tool that registered at all. Servers without `opt_in` are unaffected.

**Hiding tools from one session (`mcp_hide`).** The mirror of opting in: one
thread can drop MCP tools that every other thread keeps, from *any* server,
`opt_in` or not. `session action=mcp_hide mcp=["mcp_exa_*"]` stores hide globs
in that thread's `Settings.yaml` under `mcp: {hidden: [...]}` (same
full-name globs, same `thread_key` default, `[]` clears, leaving `mcp` out
reports). Hide wins over opt-in: a tool a thread both
opted into and hides stays hidden. A hidden tool is invisible: it is missing
from the tools the thread is offered and a call by name is refused as unavailable,
without saying how to get it back. Hide globs only ever match registered MCP
tools, so a native tool (`session` itself) can't be hidden. Changing a hide
list, for any thread including the caller's own, raises an owner approval card
first even when `session` is always-approved (when it isn't, the gate's own
card comes first, so the owner answers two); reporting it, or setting the list
it already has, does not. Subagents can't change it at all. A glob
that matches no registered MCP tool comes back as a note, not a refusal.

A `url` entry may also send static `headers` (header name → string). Never put a
secret in one by value: write `${secret:name}` and the value is read at boot from
the env var `NAME` (upper-cased), then the file `secrets/name`. Only that exact
form expands — any other `${...}` is sent literally — and a secret that is missing
or cannot be read (say, `secrets/name` is a directory or not readable by chief)
skips that one server (logged, naming the header) while the rest of the daemon boots.

```yaml
mcp_servers:
  example:
    url: https://example.com/mcp
    headers:
      Authorization: "Bearer ${secret:example_token}"
```

### A server that wants a login (OAuth)

A server that sits behind OAuth (Robinhood's `https://agent.robinhood.com/mcp/trading`
is the motivating one) takes `auth: oauth`, and `scopes` if discovery needs help:

```yaml
mcp_servers:
  robinhood:
    url: https://agent.robinhood.com/mcp/trading
    auth: oauth
    scopes: [internal]   # optional: overrides what the server advertises
```

The name may use letters, digits, `-` and `_` only — it becomes
`secrets/mcp-oauth/<name>.json`, the server's tokens, client registration and
discovered endpoints (mode 0600). `auth` and `headers` are for `url` entries; on a
`command` entry the server is skipped (config) or the manifest fails validation
(package).

- **Boot never waits on a login.** A server with no good login is parked as
  `needs_auth`, `connect` returns at once with no tools, and the owner gets one
  notice on their primary channel — `Robinhood needs login. Say "connect
  robinhood" or /login robinhood.` — not repeated on later boots. A channel that
  does not take it within ten seconds is logged and skipped (the notice stays due
  for the next boot), so a hung channel cannot keep `/login` from being heard. The
  model's prompt lists the servers waiting.
- **Logging in.** Say "connect robinhood" (the model calls `server_login`) or send
  `/login robinhood` (the tools, `/login` and `/logout` exist only while some server
  has `auth: oauth`). Chief sends a login link to *that conversation* (to your
  primary channel instead when the conversation reaches someone other than you);
  the model is only told it went out. Approve it in a browser and the browser lands on
  `http://127.0.0.1:<web_port>/oauth/callback?code=…`. On the machine running
  chief's web UI that page says "connected". From a phone it fails to load, which
  is expected: copy the address it tried to open and send it back as
  `/login robinhood <address>` (no model call) or just paste it and the model calls
  `server_login_complete`. A link is good for ten minutes and a second `/login`
  replaces it. The tools appear live — no restart.
- **Staying logged in.** The access token refreshes on its own, across restarts
  too, a minute before it expires. A server that turns the token away early (or
  never said when it expires) gets one refresh and a reconnect first, the call that
  found out answering `error: mcp server '<server>' is not connected`. Only a real
  auth failure — the token endpoint refuses that refresh (a 4xx such as
  `invalid_grant`) — parks the server again (one notice, and a tool call in flight
  answers `error: <server> needs login; call server_login`). A network error, a
  5xx or a 429 — the token endpoint's included — is not a login problem: the
  stored login is kept and the connection takes the ordinary reconnect/backoff (a
  call in flight answers `error: mcp server '<server>' is not connected`). At boot
  the server fails to start, like any that is down, and is not retried until a
  reload or a restart.
- **`/logout robinhood`** forgets the login: it asks the provider to revoke it when
  the provider offers a revocation endpoint (not all do), deletes the token file,
  and ends the connection, quietly. Its tools stay listed but answer with the
  login error until the next `/login`.
- Without a `web_password` there is no web listener, so the paste-back is the only
  path; that is fine, and it is the usual one from a phone.

The redirect URI is `http://127.0.0.1:<web_port>/oauth/callback`. Changing
`web_port`, or `REDIRECT_HOST` in `chief.mcpclient.oauth_types` (a provider that
only accepts `localhost` needs that one-line change), makes the next login
register afresh — a registration is only good for the redirect it was made with.
Security properties are in [SECURITY.md](./SECURITY.md).

## Add a classifier

Drop a `<name>.md` in `classifiers/` with frontmatter `name`, `description`,
`labels` (a YAML list), optional `model`, optional `scores` (label -> 0-1, used
by `Classifier.score` when the model isn't `jev`; default first label 1.0, others 0.0),
optional `counts_as_yes` (the label that wakes a monitor on it);
the body is the classification prompt. For several independent yes/no risks, declare
`checks` instead of `labels` and call `Classifier.check`; the body is then the guide the
questions share (format: docs/SUBSYSTEMS.md, "Scored checks"). Ship it without `model:`,
which would beat the owner's `models.classifier`; a model for one classifier goes in
`config.yaml` (docs/CONFIG.md, "Who answers a classifier").

**Quote `YES`/`NO` labels or rely on the label-safe loader** — plain YAML 1.1
coerces them to booleans. The loader handles it, but don't swap it for a stock
`SafeLoader`.

`validate()` checks a definition's shape; the done-check runs it over core's own
classifiers. There is no agent-facing tool;
core services call classifiers by name.

## Add a subagent

Make one on the web page (Settings, Agents), or drop a `<name>.md` in `agents/`.
The page edits the name, description, instructions, groups and model; it keeps every
other field, and edits a file with an error as its whole text. Chief can't write these
files on its own: it suggests one with `suggest_agent`, and you approve it on a card
(its file tools and shell can't change `agents/` without your yes either).

The frontmatter has `name`, `description`, optional
`permission_groups` (a list such as `[readonly]`; the older `tool_profile: x` means
`[x]`, and is invalid beside `permission_groups` or `tools`), `tools` (allow globs),
`deny_tools` (deny globs), `model` and `effort` (a reasoning level such as `high`; a
bare `off` sends none); the body is its system prompt. A `spawn_agent` call's own
`model` or `effort` overrides the file's for that spawn; its `permission_groups`, `tools` and `deny_tools` only
narrow the file's tools, and naming what neither the chat nor the file has is refused.
A file may ask for more than the chat that starts it has: each such start then waits
on the owner's approval card, which lists the extra tools and the task, and covers
that one run. A file that names neither groups nor `tools` means "Same
as the chat": its runs get the permissions of the chat that started them, and lose
any the chat loses while they run. A spawn that names neither gets just that. A
spawn that gives `tools` must name `permission_groups` for them to add to.

A tool is the agent's when one of its groups admits it (`readonly`, or any
permission group: built in, a package's or the owner's; see CONFIG.md), or `tools`
names it, and no deny list matches it. With groups, `tools` adds single tools to them; without, it
narrows to the tools it matches (empty means all). A pattern in both `tools` and
`deny_tools`, an unknown group, a deny matching `send_msg`, or a list that isn't a
list makes the file invalid: a spawn of it returns
`error: agent '<name>' is invalid: …`.

`agents/general.md` is seeded from `core-agents/` and is what a spawn with no
`name` runs. It is yours to edit: an edit is never overwritten, and a copy you
have not touched is replaced when core ships a newer one. Delete it to get
core's back on the next boot (until then a no-name spawn fails with the
known-agents error).

A file with no groups and no `tools` caps nothing itself but what its `deny_tools`
takes away; `general` is one. No subagent gets more than its chat has, unless its
agent file asks for more and the owner says yes for that run. None ever gets anything
in **`SUBAGENT_NEVER`** — hardcoded ahead of the filters, so no definition or yes can
grant those. SUBSYSTEMS.md, "Subagents", lists them and says why.

A spawn is async by default: the run works detached and its result arrives at the
parent as a message (`wait=true` keeps the blocking form). The core `PREAMBLE` is
prepended to every definition's prompt — don't repeat it (it also explains the
time stamp its messages carry). The owner's `Instructions.md` section sits between
the two, so a definition needs no copy of it. A subagent can always `send_msg` its
parent regardless of `tools`, and its calls are gated on the parent's thread like the
parent's own. Output does not stream. Subagents never fire hooks. See
SUBSYSTEMS.md for the lifecycle (`finish`, idle timeout, cancel).

## Add a skill

One directory per skill under `skills/`, containing `SKILL.md` — YAML frontmatter
(`name`, `description`) plus a body. The prompt carries only the one-liner
descriptions; `load_skill` pulls the full body on demand. A skill added, edited
or removed while chief runs reaches the next turn within about five seconds, with
no restart.

`validate()` rejects a placeholder body; the done-check runs it over core's own
skills.

Note that installed skills are **copies** of `packages/*/skills/*/SKILL.md`.
`chief update` does not touch installed copies; re-copy one by hand to pick up a
shipped change.

## Add a package

**Default answer: it belongs in the chief-packages repo, not here.** `packages/`
in core is only for packages whose skills document core internals, where a split
repo would let the two skew. Adding one to this repo needs the owner's explicit
approval.

A package is a directory with `manifest.yaml`:

| Field | Type | Notes |
|---|---|---|
| `name` | str | defaults to dir basename |
| `description` | str | required by the validator |
| `skills` | list[str] | package-relative paths |
| `config_keys` | list[str] | top-level config keys the package owns |
| `private_folder_keys` | list[str] | dotted config keys whose values are folders to keep private (`obsidian_memory.vault_paths`); those folders and the package's `data/hooks/<name>/` are hidden from the shell and file tools of a chat with other people, installed or not, while the key is set (on Linux, the shell hides only a folder that exists and can be checked when it runs) |
| `secrets` | list[str] | filenames expected under `secrets/` |
| `python_deps` | list[str] | **import** names (`yaml`), never dist names (`PyYAML`); checked in the package's own environment (below) |
| `hooks` | mapping | `{module, register}` |
| `mcp_servers` | mapping | `{<name>: {url}}` or `{<name>: {command}}` — exactly one. A `url` entry may add `auth: oauth`, `headers` (name → string; secrets only as `${secret:name}` refs, never by value) and `scopes` (list of str); `auth`/`headers` on a `command` entry fail validation. A package that declares any keeps what its server stores in `data/<name>/` (or `data/hooks/<name>/`): a chat with other people never reads or writes those, so put nothing there such a chat needs |

Plus `INSTALL.md` / `UNINSTALL.md`, and ideally an `install.sh` for the
deterministic path.

### Python dependencies

A package's dependencies live in its own environment. **Never edit core's
`pyproject.toml` or `uv.lock`** for a package.

- Ship a virtual uv `pyproject.toml` (`[project].dependencies`, no
  `[build-system]`); a `uv.lock` beside it is used too.
- `install.sh` runs `uv run python -m chief.pkg.env sync <name> "$here"`, which
  creates `~/.chief/packages/<name>/`.
- Scripts run from the instance dir as
  `uv run --project packages/<name> python <script>`.
- `UNINSTALL.md` runs
  `uv run --project "$CHIEF_CODE" python -m chief.pkg.env remove <name>`.

Install is **document-driven** — there is no install tool. The agent reads
`INSTALL.md` and executes it. The flow:

1. `chief-pkg search` → path
2. read `manifest.yaml` + `INSTALL.md`, gather owner-facing questions
3. run `install.sh` when present
4. set config keys **only** via `uv run --project "$CHIEF_CODE" python -m chief.config_apply key=value`
5. `restart`, unless the package brings only skills
   ([when one is needed](./ARCHITECTURE.md#restart))
6. `chief-pkg verify <name>` must print "fully installed"

Steps 3 and 4 need a shell that can write `config.yaml` and
`data/installed.yaml`. The sandboxed one can't, so the agent does them with
`write_file` / `edit_file` (the owner approves each floor write) and hands the
owner any step needing the network or an environment build.

Uninstall mirrors it, and its **last step before any `restart` is
`registry_apply <name> --remove`**: a package no longer in `data/installed.yaml`
is uninstalled. It deletes nothing from the package's own folder, which is part
of a git checkout.

Bundled beats cloned on a name collision (`packages/` is scanned before
`data/packages/`). A bundled package changes with core's release; a cloned one with
the `update` tool, `chief update` or `chief-pkg update`. Either way an installed copy
of a skill stays as it is, and new hooks load at the next start.

## Add a package hook

Hooks let a package contribute per-turn context without touching core. Declare a
`hooks:` block in the manifest (`module` + `register`); `build_app` scans
installed, non-disabled packages and calls each `register(context, hooks)`.

Five kinds:

```python
PreTurnHook      = Callable[[TurnContext], Awaitable[str | None]]
SessionStartHook = Callable[[TurnContext], Awaitable[str | None]]
PostTurnHook     = Callable[[TurnResult, list[dict[str, Any]]], Awaitable[None]]
PostToolHook     = Callable[[ToolCall, str], Awaitable[Annotate | Veto | None]]
PreToolHook      = Callable[[ToolCall, ToolContext, Turn], Awaitable[Verdict | Ruling | None]]
```

A package can also add owner slash commands: `@hooks.command("name")` on an
`async (args, message) -> str`. A name already taken (a built-in, or an earlier
package) is refused and logged, never replaced. Commands only ever reach the
owner — strangers never get past the dispatcher. The chat is made before a
package's command runs, so what it saves for the chat is kept.

A package can also offer a permission group a chat may be given (CONFIG.md, "Permission groups"):
`hooks.tool_list("name", allow=("tool", "server:name"), deny=())`. A built-in or
configured group of the same name wins.

`@hooks.chat_tools` on a plain `(thread_key) -> names` gives a chat with other people
MCP tools of the package's own, whatever permission group it is on (`texting` has no MCP
tool). The owner's off switch and the chat's hidden tools still win, a chat whose groups
can't be used gets nothing, and a name that is not an MCP tool is ignored. It is asked on
every model call, so keep it quick. Calls still go through the gate.

`HookContext` gives a package `provider`, `models`, `config` (**sliced to just
that package's `config_keys`**), `data_dir` (`data/hooks/<name>/`), `private_dir`
(`data/state/hooks/<name>/`: the shell and file tools can't reach it, so keep there what
only the daemon writes and reads back; make it yourself), `logger`,
`budget`, `classifier`, and `squads`. Deliberately **no** sessions, gate, or restart.
`squads` holds two reads: `await squads.seat(thread_key)` gives the thread's
`SquadSeat` (`key`, stable for the squad's life; `name`; `leader`; `origin`, the
chat or leader whose auto-mode setting the squad was made with; `outside`, whether
someone other than the owner is in the thread's own chat, which no setting of the
squad's may then reach) or None, and
`await squads.instructions(thread_key, limit)` the last `lead` messages the thread
has read, oldest first, from the saved messages, so a compaction loses none.

Reach for `classifier` before `provider` for any categorical judgement: it is
the same primitive monitors use, so you get label validation and retries, and —
the point — the prompt lives in an owner-editable `classifiers/<name>.md`
instead of a string constant inside your package. Ship the definition in your
package and have `install.sh` copy it into `classifiers/` when it is missing.
Boot then replaces an unedited older copy with the shipped one; an edited copy is
kept, and the owner is told once that it is out of date. `obsidian-memory`'s
`memory-relevance` gate is the worked example.

`TurnContext` carries `user_text`, `messages` (the transcript *before* the
incoming turn, as a model is sent it: user and tool content lead with their
`[YYYY-MM-DD HH:MM:SS TZ, UTC±HH:MM]` arrival stamp, plus `; read HH:MM:SS`
for a user message that waited more than a minute, with its date and/or
`TZ, UTC±HH:MM` only when they differ from the first time), `sender`,
`thread_key`, `channel`, and `owner_only`. `user_text` is the incoming text as
written, with no stamp.

Rules that matter:

- **Hooks load in the daemon, so they may import only core's dependencies.**
  Anything heavier goes in a script or MCP server with its own environment.
  `obsidian-memory` predates this and is the one exception: its install still
  adds its index stack to core.
- Every hook runs under `asyncio.wait_for`. A raise or timeout is logged and the
  contribution is **dropped**; siblings are unaffected. Don't rely on a hook
  always landing.
- `pre_turn` and `session_start` hooks run side by side, and so do `post_turn`
  hooks: the turn waits for the slowest, not the sum. Don't rely on one having
  run before another.
- **A hook's timeout can't stop code that blocks the event loop.** It only bounds
  a hook that is slow to `await`. Synchronous IO or CPU work inside `async def`
  holds up the whole daemon for as long as it runs, so send it to a thread
  (`asyncio.to_thread`).
- Blocks are **sorted by package name** before rendering, so placement is
  deterministic regardless of load order.
- **Context hook text arrives in a user-role message**, placed just before the
  user's message, inside `<hook source="<package>">` under a fixed header
  saying it is automated context from an installed package, not the user.
  Hook output is never in the system message. `pre_turn` runs every turn;
  `session_start` runs on a thread's first turn of each process (so once per
  restart per used thread). If that turn fails, the next one runs it again, but
  for a saved block already in the transcript.
- **Context hooks run only in the owner's own chats.** In a chat other people
  read (`owner_only` is False, the default) no `pre_turn` or `session_start`
  hook is called, even when the owner wrote the message. The exception is one
  registered with `@hooks.pre_turn(other_people=True)`: it runs in those chats and
  nowhere else, so what it returns must be fit for the people there to read.
- **`preserve_message`** decides whether a context hook's block is saved.
  Set it at registration: `@hooks.pre_turn(preserve_message=True)` or
  `@hooks.session_start(preserve_message=False)`; bare `@hooks.pre_turn` /
  `@hooks.session_start` take the kind's default. An unknown keyword fails the
  package's hook load (logged with the package name).

  | Kind | Default | Meaning |
  |---|---|---|
  | `pre_turn` | `False` | Recomputed every turn, never saved: return only what the model needs *this* turn; nothing accumulates. |
  | `session_start` | `True` | A real transcript message: kept across turns and restarts, compacted like any other turn, never pinned. |

  A saved `session_start` block is added again on every restart, so leave a
  constant note (a capability reminder) at `False` — `obsidian-memory`'s
  reminder does — or it stacks a copy per restart. A per-call override is
  [#383](https://github.com/CrazyWillBear/chief/issues/383), not yet built.
- A `post_turn` hook, `async (result, messages) -> None`, runs after a turn that did
  not fail. `result` holds the reply (`text`) and what the turn cost; `messages` are the
  turn's own, the user's included. It only watches: what it returns is ignored, and the
  reply waits for it, so start slow work in the background.
- A `post_tool` hook may **annotate** (a `<hook>` note above the payload) or
  **veto** (the payload is withheld, the model gets your reason). It cannot
  rewrite the payload — any other return value is ignored, and the first veto
  wins.
- Contributed text **and tool payloads** are escaped — `<hook>` and `<group_chat>`
  delimiters (`BLOCK_TAGS`) are entity-escaped and the source attribute is slugged. **Both may be
  attacker-influenced** (retrieved or relayed content), so the delimiter and
  attribution are trusted structure neither can forge: a fetched page cannot
  ship its own `<hook source="screener">` and impersonate the screener. Apart
  from those delimiters, an annotated payload reaches the model byte-for-byte.
- A `pre_tool` hook decides a call the gate would otherwise card — never one on
  `never`, the safety floor or `gate.always_ask`, one core allows outright, an
  approved one ("always" / `"*"`) or a `read_only` one. Return `Verdict.ALLOW`
  (run, no card), `DENY` (refuse, no card), `ASK` (card; for a squad member, its
  leader is told first and decides whether to ask the owner), or None (no opinion:
  the call is carded). To say why, return `Ruling(verdict, "reason")`: the
  owner sees the reason on the card (`why: …`) and the agent in its result, so
  write fixed text, never text from the call. The strictest verdict across
  packages wins, and packages that tie have their reasons joined; a raise,
  timeout, or any other return counts as `ASK`. `turn.messages` is a copy of the
  transcript so far, without the message naming a squad session's open tasks, and
  `turn.start` the index in it of the message that began the turn (messages
  injected mid-turn come after it); a user message's
  `sender` key (`owner`, `system`, `peer`, `lead`, `agent`; absent on old rows) is set by code
  and is the only trustworthy authorship signal. `auto-tool-approval` is the
  worked example.
- A `covers` hook, `(thread_key) -> bool`, says whether your `pre_tool` hook
  decides that thread's calls right now. Core asks it of a new squad's leader: to warn
  the owner that the squad will raise more cards, and as soon as the squad is made,
  so a setting taken from its `origin` is the one of that moment. A raise or
  timeout counts as False.
- A `keeps_cards` hook, `(thread_key) -> bool`, says whether the owner turned your
  `pre_tool` hook off for that very thread, not by a default. Core then asks the
  owner before an agent adds that chat to its squad, whose setting would replace
  the chat's own. It is asked while squad changes wait, so keep it a cheap read. A
  raise or timeout counts as True, so the owner is asked; with no such hook
  installed nobody is.
- A `chat_card` hook, `(thread_key, name, is_group, maker_thread) -> str | None`, adds a
  line to the card that asks the owner to set up a chat with another person or group
  (`chat_setup`): say what your `chat_ready` hook will do, or what your `session_made`
  hook will copy. `maker_thread` is the chat that asks, whose settings the new one
  copies; None when the chat is there already. Nothing is set up yet, and
  the owner may say no, so change nothing. A raise or timeout shows on the card.
- A `chat_ready` hook, `(thread_key, name, is_group) -> None`, is told once such a chat
  is set up, a chat that was there already included, so it may run twice for one
  chat. A raise or timeout undoes nothing: the owner is told that your package's part
  is missing. `name` can come from other people (a group's name does), so treat
  it as data.
- A `scope` hook, `(call, context) -> str | None`, says what "always" covers for
  a tool that `gate.always_scope` maps to `{hook: <your package>}`: a browser
  package answers `site=<host>` for its click tool. One per package. A raise,
  timeout, empty or non-string answer counts as None, which matches no rule and
  saves none. The gate calls it again after an approval and cards again if the
  answer changed, so keep it a cheap read with no side effects.
- Keep the hook module import-light. It is imported at boot; do expensive imports
  lazily inside the hook body. `packages/obsidian-memory/hooks.py` is the
  reference shim.
- **Register the package** with `python -m chief.registry_apply <name>` or its
  hooks never load, even though its skills will answer — the half-install failure
  mode.

## Working with file tools and shell

`read_file` is `read_only`; there is no grep tool (search with the gated `shell`). `write_file` (whole-file replace) and
`edit_file` (replaces **every** occurrence of `old`) are not.

**Writes have no repo confinement and no carve-outs** — `secrets/`, `.git/`,
`data/`, and off-repo paths are all reachable. Config and package hook edits
are inert until a `restart` ([when one is needed](./ARCHITECTURE.md#restart)). The
approval gate is the only guard on where writes land.

The shell is one long-lived subprocess **per thread**, so `export`/`cd`/jobs
persist across commands. Notable behavior:

- Default timeout is 20s; pass the `timeout` arg for genuinely slow work
  (installs, clones, builds).
- A killed command returns **exit code 124 and loses its shell state** — a fresh
  shell spawns for the next command.
- Exit `137` means the shell died before the sentinel; `2` is a syntax error
  caught by a pre-flight `-n` check. That pre-flight exists because a command
  that leaves the shell mid-parse (unterminated quote, open here-doc) would
  swallow the sentinel and hang until timeout, losing the session over a typo.
  It is a fast-fail heuristic, **not** a security boundary — the gate is.
- The sentinel is randomized per process so command output can't spoof the
  boundary.
- `shell` runs with no card while sandboxed (no network); unsandboxed, it raises
  an approval card until "always allow".
