# CONFIG — keys and on-disk layout

## How config resolves

A changed key waits for a restart unless `reload` applies it
([OPERATIONS.md](./OPERATIONS.md) lists which).

`config.yaml` (install-local, in the instance dir `~/.chief` — see
[On-disk layout](#on-disk-layout)) is seeded from `config.default.yaml`
(tracked template) on first install. `load_raw` returns `{}` when the file is
absent; `load_config` then collects **only the keys that are set** and has
pydantic validate them against the `Config` dataclass's annotations. A value of
the wrong shape raises `ConfigError` naming the yaml key
(`gate.never: Input should be a valid tuple, got 'shell'`). Pydantic
stops there: `Config` stays a plain frozen dataclass, and a `Config(...)` built
in code is not validated.

`_StrictLoader` raises `ConfigError` on any **duplicate mapping key** — PyYAML
would silently keep the last one, and three appended `obsidian_memory:` blocks in
production motivated the guard.

Precedence per key: `CHIEF_<KEY>` env var → `config.yaml` → the default on the
`Config` dataclass. A key written with an empty value (`web_port:` or `""`)
counts as unset, as does an empty env var. Two keys are refused when blank
rather than defaulted, because a wrong reading would fail silently:
`update.autonomy` and `provider_backends`.

### Defaults live on the schema

Each default is written once, on the dataclass in `config/schema.py`; the load
path holds none. A field named `<block>_<key>` reads `<block>.<key>` for the
blocks listed in `_SECTIONS` (`config/load.py`), and any other field reads the
top-level key of its own name — so a new field needs a line in `schema.py` and
nothing else, unless it starts a new block or wants a `CHIEF_` override
(`_ENV_KEYS`). Range checks are annotations there too (`Ratio`, `PositiveInt`);
the judgement calls with their own messages stay in `config/coerce.py`.

`mcp_servers` has no env override and only a commented example in the template.
To add an MCP server you edit `config.yaml`
and `reload` ([OPERATIONS.md](./OPERATIONS.md)). A stdio entry may also declare `env` (a `dict[str, str]`) and `cwd`
(a string path). A stdio server with no `cwd` starts in the instance folder when its
command names a path there (an argument with a `/` or a script ending), and otherwise in
chief's code folder, so write `./name` for a file of the instance, or set `cwd`. A bare
argument or relative `env` value that names a file of the instance is then not found
there, and the owner is told once. A server that starts in a folder of the
instance, or whose command or `env` names a place there that the shell can write, starts
only with a restart, never through `reload`. `env` is
opt-in, not inherited: the child process gets the
MCP SDK's minimal default set (`PATH`, `HOME`, …) plus exactly the keys listed
here, never the daemon's own environment. Chief can read a key written there, as
its shell may read `config.yaml`; give the server the path of a file in `secrets/`
instead where it takes one. An entry may also declare `timeout` (seconds, any numeric type) —
how long `McpManager.connect` waits for that one server to become ready
before failing loudly; a server that resolves or builds dependencies on its
first launch can outrun the default. Omitting it gets
`DEFAULT_CONNECT_TIMEOUT_SECONDS` (30s, `chief.mcpclient.config`). A
timed-out connect cancels its supervising task and raises naming the server
(an `auth: oauth` server is then `disabled`, and `/login` says it failed to
start); the daemon logs it and keeps booting the rest. A `url` entry may declare
`headers` (name → string); a `${secret:name}` in a value is resolved at boot from
env `NAME` then `secrets/name`, and one that is missing or unreadable skips that
server only (see [EXTENDING.md](./EXTENDING.md)). `headers` on a `command` entry is refused.
A `url` entry may also declare `auth: oauth` (the only value) and `scopes` (a list
of strings): the server then logs in through the OAuth broker instead of failing on
a 401, and is parked as `needs_auth` until the owner logs in. An unknown `auth`
value, `auth` on a `command` entry, a server name outside letters/digits/`-`/`_`,
or malformed `scopes` skips that one server with a warning. The redirect URI the
login registers is `http://127.0.0.1:<web_port>/oauth/callback`. Any entry may
set `opt_in: true` (only a real boolean counts) to hide that server's tools from
every session but those with a permission group that names it (`server:<name>`), or
that enabled its tools with `session action=mcp` (owner-approved), which is stored in
each thread's `Settings.yaml`, not in `config.yaml`;
so is the opposite, a thread hiding any server's tools from itself with
`session action=mcp_hide` (owner-approved); see [EXTENDING.md](./EXTENDING.md).

`web_host`, `web_port`, `skills_dir`, `agents_dir`, `classifiers_dir`, and
`imessage.db_path` likewise have dataclass defaults but no template line.

## Key table

| YAML key | Field | Type | Default | Env override |
|---|---|---|---|---|
| `models.<role>` | `models` | `dict[str,str]` | `{"default": "qwen/qwen3-coder"}` | — |
| `models.temperature` | `temperature` | `float` | `0.0` | — |
| `models.default_effort` | `default_effort` | `str \| None` | `None` | — |
| `model_profiles.<name>` | `model_profiles` | `dict[str,ProfileSpec]`: `{model, effort, autocompact}` | `{}` (the template ships `Everyday`) | — |
| `default_profile` | `default_profile` | `str` | `""` | — |
| `classifiers.<name>` | `classifiers` | `dict[str,ClassifierSettings]`: `model`, `threshold`, `thresholds` (below) | `{}` | — |
| `provider_base_url` | `provider_base_url` | `str` | OpenRouter v1 | `CHIEF_PROVIDER_BASE_URL` |
| `provider_backends.<n>` | `provider_backends` | `dict[str,BackendSpec]` | `{}` | via `api_key_env` |
| `provider_aliases.<n>` | `provider_aliases` | `dict[str,AliasSpec]` | `{}` | — |
| `db_path` | `db_path` | `Path` | `data/chief.db` | `CHIEF_DB_PATH` |
| `socket_path` | `socket_path` | `Path` | `data/chief.sock` | `CHIEF_SOCKET_PATH` |
| `max_concurrent_sessions` | same | `int` | `10` | `CHIEF_MAX_CONCURRENT_SESSIONS` |
| *(secret file)* | `openrouter_api_key` | `str` | `""` | `OPENROUTER_API_KEY` |
| *(secret file)* | `typesafe_api_key` | `str` | `""` | `TYPESAFE_API_KEY` |
| `typesafe.base_url` | `typesafe_base_url` | `str` | `https://api.typesafe.ai/v1` | — |
| `typesafe.model` | `typesafe_model` | `str` | `jev-latest` | — |
| `typesafe.screen_threshold` | `typesafe_screen_threshold` | `float` in `(0, 1]` | `0.85` | — |
| `typesafe.usd_per_mtok` | `typesafe_usd_per_mtok` | `float` | `0.042` | — |
| `typesafe.timeout_s` | `typesafe_timeout_s` | `float` | `10.0` | — |
| `typesafe.screen_tools` | `typesafe_screen_tools` | `tuple[str]` (fnmatch globs) | `[shell, spawn_agent, "mcp_*"]` | — |
| `gate.never` | `gate_never` | `tuple` | `()` | — |
| `gate.approved` | `gate_approved` | `tuple` | `()` | — |
| `gate.always_ask` | `gate_always_ask` | `tuple` | `()` | — |
| `gate.always_scope.<tool>` | `gate_always_scope` | `dict`: a list of argument names, or `{hook: <package>}` | `{}` | — |
| `gate.announce` | `gate_announce` | `bool` | `True` | — |
| `budget.cap_usd` | `budget_cap_usd` | `float` | `0.0` (unlimited) | — |
| `budget.warn_ratio` | `budget_warn_ratio` | `float` | `0.8` | — |
| `quiet_hours` | `quiet_hours` | `str` | `""` | — |
| `update.source` | `update_source` | `str`: `https://`, `ssh://`, `git@`, `file://` or an absolute path | the official chief repo | — |
| `web_host` | `web_host` | `str` | `127.0.0.1` | `CHIEF_WEB_HOST` |
| `web_port` | `web_port` | `int` | `8130` | `CHIEF_WEB_PORT` |
| *(secret file)* | `web_password` | `str` | `""` | `CHIEF_WEB_PASSWORD` |
| `skills_dir` | `skills_dir` | `Path` | `skills` | `CHIEF_SKILLS_DIR` |
| `agents_dir` | `agents_dir` | `Path` | `agents` | `CHIEF_AGENTS_DIR` |
| `classifiers_dir` | `classifiers_dir` | `Path` | `classifiers` | `CHIEF_CLASSIFIERS_DIR` |
| `mcp_servers.<n>` | `mcp_servers` | `dict[str,dict]` | `{}` | — |
| `packages_dir` | `packages_dir` | `Path` | `packages/` in the code dir | `CHIEF_PACKAGES_DIR` |
| `packages_repo` | `packages_repo` | `str`, as `update.source`; `""` fetches none | chief-packages repo | `CHIEF_PACKAGES_REPO` |
| `shell.timeout_seconds` | `shell_timeout_seconds` | `float` | `20.0` | — |
| `shell.output_limit` | `shell_output_limit` | `int` | `30000` (characters per stream) | — |
| `shell.sandbox` | `shell_sandbox` | `bool` | `True` | — |
| `shell.blocked_paths` | `shell_blocked_paths` | `tuple` | `()` (added to the built-in login folders) | — |
| `shell.unblocked_paths` | `shell_unblocked_paths` | `tuple` | `()` (built-in login folders to open) | — |
| `shell.network_commands` | `shell_network_commands` | `tuple` | `()` (added to the core list) | — |
| `shell.network_errors` | `shell_network_errors` | `tuple` | `()` (added to the core list) | — |
| `hooks.timeout_seconds` | `hooks_timeout_seconds` | `float` | `10.0` | — |
| `hooks.disabled` | `hooks_disabled` | `tuple` | `()` | — |
| `imessage.enabled` | `imessage_enabled` | `bool` | `False` | — |
| `imessage.owner_handles` | `imessage_owner_handles` | `tuple` | `()` | — |
| `imessage.db_path` | `imessage_db_path` | `Path` | `~/Library/Messages/chat.db` | — |
| `imessage.poll_seconds` | `imessage_poll_seconds` | `float` | `2.0` | — |
| `imessage.owner_db_path` | `imessage_owner_db_path` | `Path \| None` | `None` | — |
| `imessage.self_handles` | `imessage_self_handles` | `tuple` | `()` | — |
| `compaction.ratio` | `compaction_ratio` | `float` | `0.40` | — |
| `compaction.limit` | `compaction_limit` | `int` ≥ 0 (tokens) or `float` in (0, 1] (share of the window) | `0` | — |
| `compaction.keep_chat` | `compaction_keep_chat` | positive `int` | `10` | — |
| `compaction.keep_recent` | `compaction_keep_recent` | positive `int` | `20` | — |
| `compaction.trim_tool_tokens` | `compaction_trim_tool_tokens` | positive `int` | `1000` | — |
| `compaction.prompt_file` | `compaction_prompt_file` | `Path` | `prompts/compaction.md` in the code dir | — |
| `compaction.note_max_tokens` | `compaction_note_max_tokens` | positive `int` | `7500` | — |
| `compaction.idle_default_s` | `compaction_idle_default_s` | `int` ≥ 0 | `3600` | — |
| `compaction.idle_global_s` | `compaction_idle_global_s` | `int` ≥ 0 | `0` | — |
| `compaction.default_window` | `compaction_default_window` | `int` | `60000` | — |
| `compaction.windows.<model>` | `compaction_windows` | `dict[str,int]` | `{}` | — |
| `compaction.message_budget` | `compaction_message_budget` | `int` | `90000` | — |
| `stream.channel_defaults.<channel>` | `stream_channel_defaults` | `dict[str,StreamPolicy]` | `{imessage,web: rich}` | — |
| `subagents.max_concurrent` | `subagents_max_concurrent` | positive `int` | `6` | — |
| `subagents.idle_timeout_s` | `subagents_idle_timeout_s` | positive `int` | `1800` | — |
| `subagents.restart_wait_s` | `subagents_restart_wait_s` | `int` ≥ 0 | `600` | — |
| `squads.max_members` | `squads_max_members` | positive `int` | `6` | — |
| `squads.max_concurrent` | `squads_max_concurrent` | positive `int` | `6` | — |
| `squads.max_subagents` | `squads_max_subagents` | positive `int` | `6` | — |
| `squads.quiet_minutes` | `squads_quiet_minutes` | non-negative `int` | `10` | minutes a member may go without output before its leader (or proxy) is told; `0` is off |
| `squads.outside_wakes_per_hour` | `squads_outside_wakes_per_hour` | positive `int` | `6` | wakes a squad member whose chat has others in it may make of its leader in an hour; more of its mail waits and is read together at the next wake |
| `tool_profiles.<n>` | `tool_profiles` | `dict[str,ToolProfile]`: `{allow: [glob], deny: [glob], color: name, permissions: {chats: own\|all, internet: no\|ask\|yes}}` | `{}` | — |
| `tool_list_order` | — | `list[str]`, read by the Permission groups page only | `[]` | — |
| `peers.loop_warn_count` | `peers_loop_warn_count` | positive `int` | `8` | — |
| `peers.loop_window_s` | `peers_loop_window_s` | positive `int` | `600` | — |

A relative path, default or set, is under the instance dir.

`Config.default_model` is a derived property: `self.models["default"]`, as loaded
at boot or by the last `reload`. A `/model-global` change moves the live default,
which this does not track. With profiles, it, `default_effort` and
`compaction_limit` hold the default profile's values.

## Model profiles

A profile names what a chat runs on:

```yaml
model_profiles:
  Everyday: {model: qwen/qwen3-coder}
  Deep: {model: opus, effort: high, autocompact: 0.6}
default_profile: Everyday
```

`model` is required. `effort` is a level as for `/effort`; `autocompact` is a
compaction limit as `/autocompact` takes it in the file (tokens, or a share of the
window as a decimal). Only the owner creates, changes or deletes a profile: a hand
edit, or an agent's edit of `config.yaml`, which asks as any edit of it does.
Changes count after `reload`, with no restart.

The owner can also add, change, duplicate, delete and make default profiles under
Settings, Profiles, on the web page. A save there counts at once and is written to
`config.yaml`; renaming a profile moves its chats with it, and deleting one moves
them to the default and drops the values set in them. A chat a rename couldn't
move, through a crash or an unwritable file, is moved at the next start. The
page lists the agent files that name a profile before a rename, which changes
them, and before a delete. The default one can't be deleted.

A chat's profile is picked in its settings panel or from the model button under the
message box: a profile, "Default (name)" to follow the default, or "Other model…".
The panel marks what was changed in the chat, with Undo, and links to the profile's
row in Settings.

- **Which chat is on which.** `/model <profile>` picks one and clears the model,
  effort and limit set in that chat; `Settings.yaml` keeps it under `profile`.
  A chat that picked none follows `default_profile`, also when that changes.
- **What wins.** For model, effort and limit each: the chat's own value, else its
  profile's, else the default profile's. A chat with its own model and no profile
  is on a one-off model: its effort is its own, else the alias's, else `medium`,
  unless that model is the default profile's.
- **Commands.** `/model <profile or model>`, `/effort` and `/autocompact` change
  this chat only. `/model default` leaves the chat's profile, clearing what was
  set there; the web's "Default" model choice only clears the chat's own model.
  `/model-global <model>` (owner only), `/effort-global` and
  `/autocompact default` change the default profile;
  `/model-global <profile>` makes that one the default.
- **Subagents and squad members.** Wherever chief can name a model for one
  (`spawn_agent`, an agent file's `model`, `squad` and `session` making a
  session), it can name a profile. A session made that way is on the profile. A
  subagent takes its model and effort, live; an `effort` given by the spawn or the
  file beats the profile's. A file naming a profile or model that is gone runs on
  the default, and the result says so.
- **Names.** A profile can't be named after a model, an alias, `default` or `jev`.
- **What is wrong is said.** A broken entry is left out, a missing or unknown
  `default_profile` means the first one, and a chat whose profile is gone runs on
  the default and keeps its choice. A profile whose model was removed runs on the
  default profile's model. The owner is told of each once, and `/model` says so
  too. With no profile that works, the notice names what runs instead, and a
  change to a broken entry is refused until it is mended.
- **Older instances.** The first start writes one profile, `Everyday`, from
  `models.default`, `models.default_effort` and `compaction.limit` (or `ratio`),
  and removes those keys. Set by hand afterwards they do nothing but bring a
  notice. A release from before profiles would not see them.

Notes on specific keys:

- **`models` is merged, not replaced** — the shipped `default` role plus the
  roles you set; a blank role counts as unset.
- **`/model-global <model>` gives the default profile a model**, owner only. It
  validates the name like `/model`, writes it to `config.yaml` (comments kept) and
  counts at once, with no restart. Chats with neither their own model nor another
  profile, subagents whose agent file names no model, and the classifiers and tool
  screen (where no other model is set for them, below) use it from their next call.
  A limit the new model's known window can't take is lowered, with a warning. The
  reply lists the
  chats that have their own model. Bare `/model-global` shows the default. A failed
  write changes nothing and replies `error: …`.
- **A removed model.** A chat's `/model` choice that was an alias and no longer is one
  is *missing*: the default model is used in its place, after a `reload` and after a
  restart alike. The choice is kept, so it counts again once the alias is back.
  Choosing the name again for a chat (`/model`, `switch_model`, `session create`)
  takes it as written in that chat alone, and as the default model (`/model-global`)
  it is sent as written while it is the default. The owner is told once of each chat
  left on the default, in their own thread. A removed alias that config or a
  file still names (`models.*`, a classifier's or a subagent file's model) goes to the
  default backend as a model id if it is `vendor/model`; a bare one is left out, so the
  default model answers, except `models.downgrade`, where a spent budget then refuses
  the turn. Only names that have been aliases can be missing
  (`data/state/model-aliases.json`), and never `jev` or the default model; any other
  name goes to the default backend as a model id. The default profile's model naming a
  removed alias is sent as that bare id, so change it too.
- **`/effort-global <level>` sets the default profile's effort**, owner only. The
  level is one word, otherwise unchecked. Bare, it shows the value; `default`
  clears it. What it applies to: "Which effort a call sends", below.
- **Who answers a classifier** (`chief.classifier_models`). `jev` is a model name
  like any other: it is TypeSafe, and needs its key. The first model is, in order:

  1. `classifiers.<name>.model` in `config.yaml`
  2. `model:` in the classifier's file
  3. `models.classifier`
  4. `jev` if there is a TypeSafe key, else the backup

  Without a TypeSafe key, and while neither `models.classifier` nor
  `models.classifier_backup` is set, the older roles below still beat the file's
  `model:`, as they always did: `models.approval` for `tool-approval`, and
  `models.screen_fallback`, else `models.default_classifier`, for `injection-screen`.

  When that model errors, stalls past 40% of `hooks.timeout_seconds` (`jev`:
  `typesafe.timeout_s` if that is shorter) or gives no usable answer, the backup is
  asked. The backup is, in order:

  1. `models.classifier_backup`
  2. the older `models.screen_fallback`, for `injection-screen` only, or
     `models.approval`, for `tool-approval` (auto mode) only
  3. the older `models.default_classifier`
  4. the live default model

  This covers every classifier: the injection screen, monitor judges, auto mode's
  checks, memory relevance and those of packages. Set the model in `config.yaml`
  rather than in the file: an edited file gets no more updates. `jev` without a key
  is skipped, so the backup answers, and the owner is told at start. The owner is
  also told which files' `model:` answers instead of `models.classifier`, `jev` or an
  older role, and which names under `classifiers:` no file has. When no
  model can answer, a safety check withholds or asks. Read at boot, at each save on the
  Settings page and by `/reload`; the files are read on each call.
- **How strict a classifier is.** `classifiers.<name>.thresholds.<check>` beats the
  `threshold` of that check in the classifier's file, and
  `classifiers.injection-screen.threshold` beats `typesafe.screen_threshold`; no other
  classifier uses `threshold`. Each is a number above 0 and up to 1, and counts only
  while `jev` answers, as other models give no scores. The Classifiers section of the
  Settings page writes these keys and the models, comments kept, and applies them
  without a restart, as `/reload` does a hand edit. **Before going back to a release without these two keys, take them
  out:** it refuses to start on them, also when a failed update reverts itself.
- **`temperature` and `default_effort` are popped out of the `models` block**, not
  sibling keys.
- **`tool_profiles.<n>`** is a permission group: one a chat may be given (Permission
  groups, below), and one an agent file's or a spawn's `permission_groups` may name
  (`chief.subagents.tool_filter`). `allow` and `deny`
  are lists of tool-name globs, or `server:<name>` for exactly the tools of that
  MCP server; for a subagent an empty `allow` means every tool, but no tool in a
  group that holds nothing except `permissions`. `readonly`
  is built in and computed (every registered tool whose spec is `read_only`;
  MCP tools carry no flag, so they are out) and can't be redefined. A profile
  named `readonly`, a non-list, a key other than
  `allow`/`deny`/`color`/`permissions`, a pattern in
  both lists, or a `deny` matching `send_msg` fails boot with `ConfigError`.
  An entry named `texting` or `full` must have an `allow`. Read at
  boot; a save on the Permission groups page also applies at a chat's next model call,
  with any hand edit made to the file since. A subagent already running loses at once
  what its groups no longer allow (all of a deleted group), and never gets a tool it
  did not start with. `color` is one of `ink`, `purple`, `blue`, `teal`, `green`,
  `gold`, `rust` or `berry`; any other value shows as `ink`. A release from before
  `color` refuses to boot on an entry that has one.
- **`tool_list_order`** is the order the Permission groups page shows, top to bottom.
  A name that is no group is skipped, and a group it leaves out gets its starting
  place. Nothing that decides what a chat may do reads it.
- **Permission groups** (`chief.agent.tool_sets`) say which tools a chat is offered. A chat
  names one or more in its `Settings.yaml` (`tools: {set: …}`, below). These are built
  in, and `tool_profiles` or a package may add more:

  | group | offers |
  |---|---|
  | `texting` | `reply`, `send_msg`, `server:exa`; the default for a chat with other people |
  | `basic` | `server:exa`, `load_skill`, `text_owner`, `withdraw_approval` and the reporting tools (`send_msg`, `finish`, `squad_task`, `group_chat`) |
  | `file-ops` | `read_file`, `write_file`, `edit_file` |
  | `developer` | `basic`, `file-ops`, `shell` and `spawn_agent` |
  | `full` | everything, tools and servers added later included, unless you change it; the default for the owner's chats |

  The owner sees, makes and changes groups under Settings on the web page
  (`chief.web.permission_groups`). A change to a built-in group is saved as a whole
  entry, so it no longer follows new releases; "Back to the original" removes the entry.
  A rename or delete there updates every chat, agent file and squad that names the
  group. A running subagent keeps a renamed group and loses a deleted one's tools.

  Groups add up: a tool is offered if any of them allows it, and a `deny` counts only
  inside its own group. A tool switched off stays off whatever the groups say. A group
  that is unknown or gives neither a tool nor a permission is skipped, and the owner is told once. With none
  left, an owner's chat keeps only the reporting tools and its `on` tools, and a chat
  with other people is offered nothing; with `set: []`, which names none, it still has
  its `on` tools. The panel warns before it gives a chat with other people a group or
  tool that lets them steer chief (`load_skill` included).
  A squad's starting permission groups are these same names: a member an agent adds
  never starts past them, nor past its maker's groups and `permissions`. A chat that
  exists and has more joins by an agent only with your yes. The owner can give any
  member more.

  **Everything except …** Give `full` a `deny`, and every chat of yours is without those
  tools; a group given to one chat besides `full` puts them back there alone:

  ```yaml
  tool_profiles:
    full:
      allow: ["*", mcp_mail_read]   # this one stays
      deny: ["server:mail"]         # the rest of Mail, tools it adds later included
      permissions: {chats: all}     # without this line your chats read only their own
    mail: {allow: ["server:mail"]}  # for the one chat
  ```

  A server marked `opt_in: true` is off without any `deny`: a group gives its tools only by
  a tool's exact name, `server:<name>` or a pattern of that server (`mcp_mail_*`). `"*"` and
  `mcp_*` don't, and a tool in a chat's own `on` is given there. `texting`, `basic` and
  `developer` name `server:exa`: with `exa` marked `opt_in`, every chat on one of them has
  web search. To keep it off there, change the group so that it doesn't name it.

  In any group, a tool's exact name in `allow` beats a `server:<name>` entry in `deny`;
  nothing else beats a `deny`. A chat made by one on `full` gets `full` alone, without the
  groups and tools put on top, and `session create`'s answer names those. A release from
  before this refuses to boot on an entry named `full`, so remove it before going back.
  A chat's prompt lists the skills only while it is offered `load_skill`.
- **`permissions: {chats: own|all}`** on a permission group says whose
  stored messages a chat with that group may read (the `chat-history` skill): only its
  own, or every chat's. Of the built-in groups only `full` has `all`; one without the
  block has `own`, and a bad block counts as `own` with a boot warning. `all` in any of
  a chat's groups is enough. It counts only for chats: a subagent may read what its chat
  may, whatever groups it is given. The same block in a chat's `Settings.yaml` beats its
  groups either way, and the chat's settings panel sets it. The Permission groups page
  has a switch for each of the three permissions; one you don't touch keeps its entry as written. Turning the internet on
  there always asks first.
  On a Mac, `imsg` reads Messages' own files, so in the shell it needs `all`
  ([SECURITY.md](./SECURITY.md), "Reading chats").
- **`permissions: {internet: no|ask|yes}`**, in the same two places and the same panel, says
  whether the chat's terminal commands get the internet: never, after your approval (the
  default), or without asking. A group with `yes` gives it, and `no` in a group takes nothing
  away; in a chat's own `Settings.yaml` each of the three beats its groups. A bad entry
  counts as `no`. The chat's `ask` rules still ask under `yes`, and a command that makes
  another app act (`osascript`, `imsg send`) always does. Scheduled commands stay
  offline whatever is set, and it does nothing with `shell.sandbox: false`. It covers the
  terminal only, not web search or connected services. A group may give permissions and
  no tools ([SECURITY.md](./SECURITY.md), "Internet from the terminal").
- **`permissions: {files: own|any}`**, in the same two places, says which files the file
  tools reach: the chat's own folder (and its worktree in a squad), or any; in a chat with
  other people also what of the instance the terminal sees. The default is
  `any` in your own chats and `own` in a chat with other people. With `any` there, a
  change outside the chat's own folder still asks you each time, and "Always" covers that
  one folder without its subfolders. It does not hold the shell of your own chats
  ([SECURITY.md](./SECURITY.md), "Files a chat can reach").
- **Secrets never come from YAML.** `openrouter_api_key`, `typesafe_api_key`,
  and `web_password` read env first, then `secrets/<name>`. No TypeSafe key is
  first-class: the classifiers' backup model answers instead of `jev` (above).
  Empty `web_password` means the web UI fails closed and no listener is built.
- **`provider_backends.<n>.kind`** is `openai` (default; any OpenAI-compatible
  `base_url`) or `anthropic` (native Messages API; `base_url` defaults to
  `https://api.anthropic.com/v1`). Any other kind, or an `openai` backend with no
  `base_url`, fails boot, as does a `base_url` (or `provider_base_url`) that is not
  `http(s)` with a host, and an `api_key_env` or `api_key_secret` naming one of
  chief's own web login secrets (`CHIEF_WEB_PASSWORD`, or a path that leads to the
  web password's or the session secret's file). A backend must end each stream with its finish
  signal: `[DONE]` or a non-null `finish_reason` (openai), `message_stop` or a
  non-null `stop_reason` (anthropic). A stream that closes without one is
  refused as cut off and never stored. Ollama, LM Studio and vLLM are not
  confirmed to send either, so a local server that sends neither is refused.
  The anthropic backend prices calls from a built-in
  per-model table (`chief.provider.anthropic_wire.PRICES`, and `LONG_PRICES` for a
  model that charges more for long prompts); an unlisted model
  is budgeted at the table's top rate (with a one-time warning), never 0. It
  sends no `temperature` — newer Claude models fix their own sampling. A
  backend's old `send_temperature` / `reasoning_effort` keys are ignored with
  one boot warning; sampling now lives on each alias (below).
- **`provider_aliases.<n>.effort` / `.temperature`** pick what calls to that
  model send (`chief.provider.sampling`). `effort` is the model's own
  reasoning effort, passed through unvalidated (`low` … `xhigh`, `max`, …);
  unset means `medium`, and `off` never sends one. `temperature: off` stops
  sending `models.temperature` to it. A bare `off`/`no` counts as off.
- **Which effort a call sends.** An alias with `effort: off` sends none, whatever
  else is set. Otherwise the first of these that is set:

  1. the chat's own: `/effort <level>`, kept under `effort` in its
     `sessions/<thread>/Settings.yaml`. `/effort off` sends none, `/effort default`
     clears it, and the agent's `session` create `effort` seeds it on a new chat
  2. its profile's `effort`
  3. the default profile's, if the chat picked a profile or runs on the default
     profile's model
  4. the alias's `effort`
  5. `medium`

  So a one-off model keeps what its alias says. Bare `/effort` says which one applies.
  A squad member is a chat like any other. A subagent run follows the same order
  for its model, where its own effort is the spawn's `effort`, else its agent
  file's; it does not inherit the parent chat's `/effort`. Background calls
  (compaction, classifiers, the screen) skip 1 to 3. Wire: the `openai` kind
  sends a top-level `reasoning_effort`, the `anthropic` kind `output_config.effort`.
- **A refused setting turns itself off.** On an HTTP 400 whose error message
  names `reasoning_effort`, `output_config`, `effort` or `reasoning` as a word,
  the same call retries at `medium`; the thread's `/effort` is cleared (a refused
  default effort stays set but counts as `medium` on that model, until a restart, a
  `reload` of the provider settings or the next time it is set, and the notice says that `config.yaml` still has it) and
  the owner told `<model> rejected <level>; using medium`. If `medium` is refused
  too, it retries without effort and `turn_off` writes `effort: off` on that model's
  alias (an unaliased model gets `{backend: default, model: <id>}`):
  `<model> doesn't take effort; turned it off in config.yaml` (or `… until
  restart` when the file could not be saved). A 400 naming `temperature` does
  the same for the temperature, if one was sent (the `anthropic` kind never
  sends it). Only the message counts (`error.message`, else the whole body when
  it is not JSON), never OpenRouter's `metadata.raw`, and with the model's own
  id cut out first, so an invalid-model 400 for `microsoft/phi-4-reasoning` is
  no refusal. Any other 400 reaches the owner with a hint to set those by hand.
- **`gate.approved` holds the "always allow" rules**, yours and the ones an
  "always everywhere" answer adds. "Always here" saves to the chat's own
  `Settings.yaml` instead (below). Each is one string, matched by equality
  (nothing is parsed back):
  - `send_email`: every call of that tool.
  - `shell: git push`: one part of a networked command, named by what it runs:
    the program plus its second word when that reads as a subcommand (`shell:
    curl` for a URL, `shell: git push`), or a runner's program (`shell: uv run
    pytest`, `shell: npx eslint`, `shell: python -m http.server`). It grants
    network only, and every part of a compound command needs its own rule. A
    command with a program path or a variable assignment matches none, and one
    with an option before the subcommand or a wrapper saves none
    (docs/SECURITY.md). Rules saved before that naming still count.
    `/approvals rules` lists them and marks the broad ones (`shell: curl`,
    `shell: uv run`), which cover every run of that program. To remove one,
    delete its line here and restart chief.
  - `apps: python3 a.py`: on a Mac, the same for a command that may also make other
    apps act; "Always" on a card that asked for that saves it. A `shell: …` rule is
    enough for a part that says so itself (`osascript`, `imsg send`).
  - `t(item="A", command="x")`: a tool with an argument scope, the arguments in
    the scope's order, each JSON-encoded; a missing one is `null`.
  - `t(site=github.com)`: a tool with a hook scope, whatever its hook answered.

  `"*"` approves every tool; `gate.never` still wins. Neither `"*"` nor a bare
  name covers a tool in `gate.always_scope`, except `send_msg` while the config
  has no entry for it (core scopes it, below), and no rule covers network except
  `shell:` ones. In a chat with other people neither clears `send_msg` or `reply`,
  and no hook clears a `send_msg` to one of the owner's chats (SECURITY.md).
- **`gate.always_scope` narrows what "always" covers for a tool.**
  `{mcp_vault_fill: [item]}` records the values of those arguments;
  `{mcp_browser_click: {hook: playwright}}` records what that package's `scope`
  hook reads at call time (docs/EXTENDING.md). An empty list, or any other
  shape, fails boot. Packages add entries at install. Without an entry, core
  scopes `send_msg` to `to`, `cc` and `bcc`, so "always" covers only the
  recipients a send names; an entry here replaces that. A plain `send_msg` rule
  saved before still approves sends unless an entry here names `send_msg`.
- **`gate.always_ask` tools card every call**, over `"*"` and saved rules; a yes
  or "always" runs that one call. Packages add their own tools here at install.
- **`imessage.enabled` also requires `sys.platform == "darwin"`.**
- **`imessage.mode` is gone.** Chief always has its own Apple ID, in its own
  user session. A leftover `mode: dedicated` is ignored; any other value is
  refused at boot, since a chief sharing the owner's Apple ID is no longer
  supported (docs/OPERATIONS.md has the account setup).
- **`imessage.owner_db_path` + `imessage.self_handles` are the dual-store
  reach.** Chief has its own `chat.db`, so the owner's conversations — and the
  monitors on them — live in a store chief does not own. Setting
  `owner_db_path` makes chief poll that store read-only alongside its own; each
  store carries its own cursor, because rowids are per-store and one shared
  cursor swallows everything below the higher rowid. `self_handles` is the
  matching safety catch: **chief's own replies land in the owner's store as
  ordinary `is_from_me = 0` rows from chief's handle**, so rows from these
  handles are dropped when read from the owner's store. Set both or neither:
  `owner_db_path` alone is refused at boot. This reach is a deliberate exception
  to the account boundary — see docs/SECURITY.md.
- **`quiet_hours` is `"HH:MM-HH:MM"`** and may span midnight; prompt-waking
  schedule fires inside the window defer to its end (command schedules run
  silently and are never deferred).
- **`compaction` limit: the chat's own, else its profile's.** A chat's own limit
  is `autocompact` in its `Settings.yaml`, set by `/autocompact <amount>`
  (`100`, `100k` or `1m` tokens, or `40%` or `0.4` of the window;
  `/autocompact default` removes it). Without one, its profile's `autocompact`
  applies, else the default profile's (`/autocompact default <amount>` sets it,
  `/autocompact default clear` removes it), else 300,000 tokens. In a file with no
  profiles, `compaction.limit` stands for the default one's. Both hold a whole number of tokens or a share as a decimal
  (`0.4`; `1.0` is all of it, `1` is one token). A share is stored as it is and
  worked out against the window each turn, so it follows a change of model.
  The most is 95% of the model's window. A higher one set by a command or on the
  page is saved as 95% (of the chat's model for its own limit, of the default
  model for the default), with a warning that names both numbers; one written in
  the file is held to 95% each time it is used, and so is any while the window is
  only assumed, which lowers nothing that is saved. An amount below the chat's
  smallest workable limit is refused, and the reply names that limit. A
  `compaction.ratio` other than its `0.40` default, with no limit set, keeps
  the older rule, `ratio * window`, capped at 95% too. A hand edit of
  `autocompact` applies at the next turn. The limit is measured on the messages
  plus everything else each call sends (system prompt, tool specs, hook
  context), calibrated after every turn against the provider's reported prompt
  size. The window tracks the thread's *current* model, resolved per turn: a
  `compaction.windows.<model>` override wins; else it is fetched once from
  OpenRouter's `/models` metadata (OpenRouter-backed models only); else
  `default_window`. Set a `windows` entry for any model on a non-OpenRouter
  backend (a local proxy). `/compact [focus]` forces a compaction of this thread
  now regardless of the threshold, the text steering what the note keeps;
  `/compact thread=<key> [focus]` (and `chief compact <thread> [focus]`) names
  another thread. `/context` shows how full the thread is against the limit, and
  `/autocompact` shows the same limit with its source.
  The owner is told "Compacting before getting back to you…" when a threshold
  compaction is about to run on their thread; on a thread that reaches someone
  else, only an open cockpit view of that thread shows it; the owner's phone and
  other surfaces are not told.
- **A chat too long for its model recovers.** When a turn's request is refused
  as too long, the chat is compacted and the request sent once more, keeping the
  tool results already in the turn (no tool runs again). With nothing older to
  fold, the turn's long tool output is trimmed instead, without a note. With nothing to
  shorten either way, a failed compaction or a second refusal, the model's error is shown.
- **Subagents compact too**, between the model calls of a run, at the
  `autocompact` of the profile they run on, else the default profile's
  (docs/SUBSYSTEMS.md, "Subagents").
- **A compaction keeps the last `keep_chat` chat messages verbatim** — a user
  message, or an assistant message that calls no tools — and never more than
  `keep_recent` messages of any kind, so a long tool run keeps only its last
  steps (a `keep_recent` below `keep_chat` is raised to it, with a warning).
  The kept tail never opens on a tool result whose call was folded away; when
  it opens mid-turn, the user
  message that started that turn is kept too, in front of it. Kept tool results
  and tool-call string arguments over `trim_tool_tokens` keep their first and
  last half of that budget around `[trimmed for compaction]`; user and assistant
  text is never trimmed. A second `/compact` with nothing older than the kept
  messages is "nothing to compact".
- **The thread's own model writes the note.** It gets the whole transcript under
  the thread's last system prompt, then `compaction.prompt_file` (read fresh
  every compaction), then how many messages stay and any `/compact` focus. A
  note over `note_max_tokens` (chars/4) goes back for trimming — three
  reminders, so four attempts — and an empty or still-too-long note fails the
  compaction. A request the model refuses as too long for its context is retried
  once with tool output trimmed and the older half of the transcript left out.
  A failed compaction changes nothing: the turn that tripped it runs on the full
  history, `/compact` replies `compaction failed: <reason>`, and the thread
  skips its threshold compaction for the next 5 turns before trying again. A
  missing or blank prompt file is a failure too.
- **Idle compaction** compacts a thread once it has sat idle: `/idle-compact
  on|<duration>|off|clear` sets it for one thread (`on` is `idle_default_s`),
  `/idle-compact global ...` for every thread without a setting of its own
  (`idle_global_s`, written to `config.yaml`; `0` is off, which is the default
  everywhere). A thread's own setting beats the global one. It covers every
  thread with a session — `cli:`, cron, group and subagent threads too — and a
  global setting compacts all of them, so per-thread is the intended use. Each
  idle stretch compacts once and any turn starts a new one; a turn in flight is
  never interrupted, and an owner message that queues behind a compaction is
  told why. A failed compaction is retried once at the next check (every
  minute), then waits for the thread's next turn. The timer is stored on the
  session row (`idle_compact_s`, `last_turn_at`, `idle_compacted`), so a thread
  already overdue at boot compacts on the first check; a thread that has not had
  a turn since the feature arrived has no timer until its next one.
- **`compaction.message_budget`** also compacts a thread whose audience is more
  than the owner (a group chat, a friend's 1:1, a monitor's named session —
  anything `policy.owner_audience` rejects) once its messages alone pass that
  many tokens; the leading summary note and the system prompt do not count.
  It keeps the same tail plus the summary, as the window path does.
  `0` turns it off; owner threads only ever use the window.
- **`stream.channel_defaults` seeds the per-thread live stream policy** — each
  channel maps to `{deltas, tools, results: lazy|inline|off, send_guard}`,
  fields unset default off. `imessage` and `web` ship rich (the observer
  surfaces); unlisted channels resolve coarse (tick-only). A session row's own
  `stream_policy` override (the agent's `session` create tool) beats the channel
  default (`chief.policy.resolve`). It governs the **live stream only** — a bad
  `results` mode is refused at boot; `/history` always renders the full
  transcript regardless of policy.
- **`squads.*` caps a squad.** `max_members` is how many members a squad takes
  before an agent's add raises a card for the owner; the owner's own adds are not
  capped. `max_concurrent` caps member turns, apart from `max_concurrent_sessions`.
  `max_subagents` is the members' own pool for subagents, and one member holds at
  most 3 of it. `outside_wakes_per_hour` caps how often a member whose chat has
  others in it wakes its leader; the rest of its mail waits, read at the next wake.

### The owner_handles coercion trap

`_as_handles` turns `None`/`""` into `()`, a `str` into a 1-tuple, and a list into
per-element strings — but **raises `ConfigError` on an int or mapping**. This
matters because a bare `owner_handles: +15551234567` parses as the integer
`15551234567`, silently dropping the `+`. Quote handles.

## Writing config programmatically

- **`merge_config(updates, path)`** deep-merges into `config.yaml`. Recurses
  into dict/dict, replaces everything else. It is a ruamel round-trip, so every
  comment and the layout survive; a new nested key goes first in its block, so
  the comments above the next section stay put. The file is written (its mode
  kept) only once the result loads through `load_config`; otherwise it raises
  `ConfigError` and the file is untouched. The write is in place, not a rename,
  so the shell sandbox's read-only bind on the file stays; a power cut during
  that one small write can leave it short. A symlinked `config.yaml` stays a
  link: its target is what gets written.
- **`turn_off(path, alias, setting, …)`** is the same write, used when a
  provider rejects `effort` or `temperature`: it sets `<setting>: off` on that
  alias (creating `{backend: default, model: <id>}` for an unaliased model)
  and ends the line with `# auto: provider rejected <setting> (<date>)`. A
  failed write is logged, never raised.
- **`python -m chief.config_apply dotted.key=<yaml-value>`** is the CLI package
  installers must use. The RHS goes through `yaml.safe_load`, so bools, numbers,
  and lists work. All the arguments are one write, so keys only valid together
  (`imessage.owner_db_path` + `imessage.self_handles`) go in one call. It exists
  so `install.sh` scripts set keys byte-exactly instead of the model retyping
  YAML (#185).

**`config.yaml` lives outside the checkout, so git offers no undo for a bad
config write** — tracking this file would push `owner_handles` to a published
repo. `data/config-history/` is the undo, restored by hand (see below). The
`restart` and `update` tools refuse a config chief could not start from: one
that will not *load*, an alias naming an unknown backend, or quiet hours or
shell folders that do not parse. A missing model key does not refuse. Never
hand-edit config from a package install; use `config_apply`.

### Recovering a bad config

`data/config-history/` holds a timestamped copy of every `config.yaml` that
booted healthy, newest last, written only when the content changed — so the
directory is a record of changes, not of restarts. Deliberately plain files
rather than a git repo: `ls` is the history, `diff` is the diff, `cp` is the
restore.

```
cd ~/.chief                                   # or $CHIEF_HOME
ls data/config-history/                       # what changed, and when
diff data/config-history/<prev>.yaml config.yaml   # what this change did
cp data/config-history/<prev>.yaml config.yaml     # put it back, then restart
```

Restoring by hand, the newest entry is usually what is live now, so the one to
copy back is the second-to-last. The last 20 changes are kept. A config too
broken to boot never enters the history — every entry is one that *booted*,
which is not the same as one that was right: the config you most often need to
restore *from* is a bad one that came up fine (`gate: {approved: ["*"]}` parses
and boots).

**Nothing restores automatically.** A config that loads but breaks the boot
leaves the service manager relaunching a daemon that keeps failing until
`config.yaml` is fixed by hand.

## On-disk layout

chief is two directories:

- **The code dir** — the git checkout (`/opt/chief` from the one-liner). It holds only code: `src/`, the bundled `packages/`, `prompts/`,
  `core-skills/`, `core-classifiers/`, `core-agents/`, `core-sessions/`,
  `config.default.yaml` and these docs.
- **The instance dir** — `~/.chief` in chief's own home, or `CHIEF_HOME` when set (created mode
  0700). It holds everything that makes this install itself: `config.yaml`,
  `secrets/`, `data/`, `skills/`, `agents/`, `classifiers/`, `squads/<squad>/Instructions.md` (a squad's standing brief, kept beside its shared folder rather than in it), `worktrees/<squad>/<name>`
  (a squad member's git worktree, kept out of the instance history), `packages/` (one
  Python environment per package that has dependencies).

Every `chief` process moves into the instance dir as it starts
(`src/chief/home.py`), so every relative path here and in `config.yaml` is under
it. Only the code-owned defaults (`packages_dir`, `compaction.prompt_file`)
point into the code dir. What chief spawns inherits `CHIEF_HOME` and
`CHIEF_CODE`; the instance dir is not a uv project, so commands run there name
the code dir (`uv run --project "$CHIEF_CODE" python -m chief.…`). Boot seeds
`skills/`, `classifiers/` and `agents/` from `core-skills/`, `core-classifiers/`
and `core-agents/`, and each installed bundled package's `classifiers/`: where a
file is missing, or is still an unedited older version of its source's. In a classifier
copy a `model:` line of its own, or none, is no edit: the copy is updated and that stays
so. An unedited one also keeps its line when the new version names none. An edited
classifier keeps its wording, but a check that is new in `checks` is added to it, once: one
the owner deletes later stays away. What each copy was last compared with is in
`classifiers/.chief-shipped.json`, which chief writes; without it, an edited copy counts
as differing until the owner settles it on the Settings page. A core file
listed in `_RETIRED` in `instance_seed.py` (the `swarm` skill, now `squads`) is removed when it
is still an unedited copy; an edited one is kept, and the owner is told once. Any other
core file no longer shipped stays. `core-sessions/` is not boot-seeded: it is read when
a new iMessage thread is created (see `sessions/<thread>/` under `data/`).

### `data/` — all daemon-written

| Path | Contents |
|---|---|
| `state/` | what the daemon alone reads and writes: hidden from the sandboxed shell and the file tools. It is `state/` beside whatever `db_path` names: that key sets the data dir (its folder) and the database's file name |
| `state/chief.db` | sqlite sessions + transcripts; made and upgraded at boot |
| `state/chief.db.before-upgrade` | the database as it was before the last upgrade steps, deleted after a week (OPERATIONS.md, "Database upgrades") |
| `state/imessage_held.json` | texts chief sent the owner while its desktop was closed on a Mac, sent when it opens; one that keeps failing is tried for a day |
| `state/imessage_problem` | why chief can't read its Messages, while it can't |
| `state/inflight_turns.json` | messages chief holds unanswered, replayed after a restart |
| `state/model-aliases.json` | every name that has been an alias, to tell a removed one from a provider's own model id |
| `state/model-profiles.json` | every name that has been a model profile, to tell a deleted one from a model id |
| `state/models-as-written.json` | which chats have chosen a removed alias as written since it went |
| `state/missing-model-told.json` | the chats the owner has been told are set to a removed alias |
| `state/mcp-start-notified.json` | MCP servers the owner has already been told read a name from the instance that they now look for in the code folder |
| `state/mcp-oauth-notified.json` | MCP servers the owner has already been told need a login (cleared by a successful login). Best effort: when it cannot be written the daemon logs that and remembers only until the next restart |
| `state/imessage_cursor` (`.owner`, `.base`) | the last row read in each Messages database, and where reading first started |
| `state/monitor_seen.json` | the newest line each monitor's last wake showed |
| `state/restart_notice.json` | the thread that asked for a restart |
| `state/subagent_notices.json` | what to tell the parents of subagents a restart ended |
| `state/update_status.json` | the cached answer to "is a newer release out?" |
| `state/shell-sandbox-status` | the shell sandbox status the owner was last told |
| `state/hooks/<package>/` | a package's files the shell can't reach, such as the memory index |
| `state/taken-over` | there once a boot has moved in what an older release kept in `data/` |
| `chief.db`, `inflight_turns.json` | links into `state/`, so a reverted update still finds its data. Chief never reads them; boot moves an older release's real files into `state/` once |
| `sessions/<thread>/` | per-thread files. `Settings.yaml` holds the thread's `name` (what the owner calls the chat on the web page; display only, its key stays), its `model` and `effort` (`/effort`) overrides and its own `autocompact` limit, in tokens or as a share of the window (`/autocompact`), its `mcp` globs (`shown`: opt-in tools it sees; `hidden`: MCP tools it never sees; a bad `mcp` block hides them all), its gate rules (`allow`: what "Always here" saved, cleared in this chat only; `ask`: hand-written, cards every call of those tools in this chat, once only; `send_msg(to="x")` cards any send that reaches `x` in `to`, `cc` or `bcc`; a `shell: …` ask rule cards a networked command whose words include the rule's words in order, as written or with its quotes removed and ignoring case, so it catches the usual ways of writing that command (`git -C . push`, `timeout 9 git push`, `sh -c 'git push'`, `/usr/bin/git push`, `git pu''sh`, `GIT Push`), and may card more than the command runs; a script file, an alias or an encoded command can still hide what runs, so plain `shell` in `ask`, which cards every command, is the only sure catch; a command that can't be read, or that expands or globs (`$`, `{`, `*`, `?`), is carded when any `shell: …` ask rule is set, and a scoped call whose value can't be read when any of its `name(…)` ask rules is set; an `allow` rule matches its parts exactly), `auto: true|false` is the chat's own auto mode (`/auto-mode-this-session`; absent, it follows the global switch), `permissions: {chats: own\|all, internet: no\|ask\|yes, files: own\|any}` says whose messages the chat may read, whether its terminal commands get the internet and which files its file tools reach (absent, its permission groups decide; see above; read live, and a bad entry counts as its narrowest value), and `pinned: true` keeps the chat at the top of the web sidebar (display only), and `tools` is the chat's tool offer (`session action=tools`; the web chat's settings panel writes the same entries, and the other keys here but `mcp` and `pinned`, each change in one write and through the same checks): `off` maps each tool taken from the chat to the session that took it (`server:<name>` takes a whole MCP server, tools it adds later included; an exact name in `on` beats that entry, and an exact name in `off` beats everything) (`owner` for one the owner switched off, which no session can give back; a tool whose holder is deleted or can no longer change the chat can be given back; a session named `owner` cannot change any chat's tools), while `set` names the chat's permission group, or several, which add up (see "Permission groups" above); an empty `set: []` is a chat whose last group was taken away: it has no tools from groups, where no `set` at all means `full` in the owner's chats, and `on` adds tool names on top. In a chat only the owner is in, `on` without `set` adds only what a changed `full` leaves out, so an owner's chat made from one with no `set` does not copy it; a chat with other people and no `set` takes `texting`, so its `on` always counts. The panel's On and Ask both put a tool in `on` that the chat's groups don't give, or whose server is off, and Ask adds its `ask` rule; a choice that is just what the groups give writes nothing, so the tool goes on following them; `unasked: [send_msg]`, which only the panel's On for Message another chat writes, lets a chat with other people message your own chats without a card (`send_msg` in `on` only offers it); a hand-typed `on:`/`off:` key is read as that name, and a bad `tools` block is not ignored but offers only the reporting tools (nothing in a chat with other people) until it is fixed. A session made by `session create` or a squad copies its maker's `ask` rules, `tools` block and hidden `mcp` globs, except that a chat with other people made from an owner's chat gets only the block's `off` and starts on `texting` alone; a maker with a bad one of those makes no session until it is fixed; a maker whose chat has other people in it makes only chats with other people, never a web, cli or owner-handle chat, and its permission group is written into the new chat's `set`, the default `texting` included, while its `unasked` is not copied, since only the owner lets a chat message theirs unasked; a `session` delete of a chat with limits its maker's chats would lack, a narrower permission group included, is carded. A settings file that cannot be used (unreadable, over 8000 chars, not valid YAML, not a mapping, or in a symlinked folder, which is never followed) makes every call in its chat ask the owner, turns auto mode off, and refuses saves until it is fixed. A bad single key is kept as written and reported: a bad `ask` asks every call of the chat, a bad `auto` is off, a bad `tools` offers only the reporting tools (nothing in a chat with other people), a bad `mcp` hides every MCP tool, and any other bad key is ignored. A hand edit to `model`, `effort` or `mcp` applies when the session is next created (the chat's first turn after a restart) or on `/clear`; the other keys apply once the file's mtime or size changes; the owner is told once about a bad file; a rule save that would make the file over 8000 chars is refused, and its card says the rule was not saved. The daemon rereads the file when its mtime or size changes, so its own writes keep a hand edit rather than revert it. `Instructions.md` (`data/sessions/<thread>/Instructions.md`) holds the session's own instructions: read fresh every turn, placed after the global instructions, and cut at 8000 chars with a visible marker. The sandboxed shell cannot write either file (`data/sessions/` is read-only to it). An agent file-tool write to either file is on the safety floor: always an owner-only approval card, which no saved rule, auto mode or approval hook can clear. Every new thread's `Instructions.md` is seeded when its row is created: an iMessage thread's from `core-sessions/imessage/Instructions.md` (the plain-text style note, which the owner may edit per thread), any other thread's empty; a deleted one is not re-created, and threads that already existed are not seeded. `/clear` keeps the directory; a chat that is first made takes nothing from a folder already there: its `Settings.yaml` and `Instructions.md` are removed before it gets its own (nothing is deleted through a symlinked folder), so write a hand-written `Instructions.md` once the chat exists; deleting the thread (`session` delete, `/prune`, web ×) removes it; boot removes directories with no session row. A symlinked thread folder makes every call in its chat ask until the link is removed, and deleting the thread unlinks the link, leaving its target alone |
| `squads/<squad key>/` | a squad's shared files, kept when the squad is deleted; tracked by the instance history, so `/rollback` covers them |
| `chief.sock` | unix socket for `chief cli` |
| `audit.jsonl` | every gated tool call, each classifier run (`classifier`: which one, the model that answered, whether it was the backup; never the text), each change made on the Classifiers section (`classifier_settings`: the action, the classifier, its models, scores and check names, and any watches deleted; never the wording), each MCP login step (`mcp_auth_*`: server + reason only), and each schedule a chat's delete ended (`schedule_ended`: its id, chat, maker and what it `was`: when it ran, its description and its command or the chat it woke) |
| `state/accessibility.json` | the motion and colour choices made on the Settings page's Accessibility section; not a `config.yaml` key. Missing or damaged, the defaults apply |
| `state/stale-copies.json` | what the owner was told once at boot: edited copies of shipped files, named iMessage chats that now start on `texting`, and four notices about classifiers: `jev` named without a TypeSafe key, files whose `model:` answers instead of another model, names under `classifiers:` that no file has, and files that are not used because another file has their name. A classifier notice is sent again when what it says changes, or when it applies again after a start where it did not |
| `state/left-behind-schedules-told` | the ids of schedules the owner was told at boot still run for a chat that is gone (named once each; a notice that can't be recorded in the owner's main chat is tried at the next boot). A command the owner kept at a delete is not among them. Nothing is deleted; the owner ends one by asking chief |
| `gate_approved.json` | legacy "always allow" names, read but no longer written: "always" now adds to `gate.approved` in `config.yaml` |
| `installed.yaml` | package install registry |
| `config-history/` | a copy of every `config.yaml` that booted healthy (see above) |
| `packages/` | clone of `packages_repo`, moved forward by the `update` tool, `chief update` and `chief-pkg` |
| `hooks/<package>/` | per-package hook scratch state |
| `memory/` | `Soul.md` (boot writes a starter when it is missing and never changes an existing one; empty means no Soul), the global `Instructions.md`, and a memory package's notes (its own git repo when one makes it so) |
| `chief.log` | daemon stdout/stderr on macOS / `--no-service` (systemd uses journald). The daemon's own lines are JSON, one object per line: `ts`, `level`, `logger`, `msg`, and `exc` on an exception |

### `secrets/`

One file per secret, no extension, `chmod 0600` by the wizard. An env var of the
same purpose wins. **Never commit one**, and never paste a value into chat.

| File | Value |
|---|---|
| `openrouter_api_key` | OpenRouter API key (<https://openrouter.ai/settings/keys>) — the model auth; without it chief cannot chat. Env: `OPENROUTER_API_KEY` |
| `web_password` | The web UI owner password; without it the web UI stays locked (fail closed). Env: `CHIEF_WEB_PASSWORD` |
| `typesafe_api_key` | Optional, for the injection screen. Env: `TYPESAFE_API_KEY` |

The wizard sets these; re-run it any time with `chief wizard`.

- **MCP server secrets.** A static header for an `mcp_servers` entry reads its
  secret from a file here (or the upper-cased env var) by reference —
  `${secret:example_token}` reads `secrets/example_token`; never put the value
  in `config.yaml`.
- **Package secrets** are declared in the package's manifest (e.g. Google OAuth
  files); the agent asks you to place each file here during the install.
- `provider_backends[*].api_key_secret` resolves relative to this directory: a
  file's name, or a path to it, relative (`models/proxy`, `./proxy`) or absolute.
- `mcp-oauth/<server>.json` is the one daemon-written exception: the OAuth
  tokens, client registration and discovered endpoints (where the provider's
  token endpoint is) of an `auth: oauth` MCP server (mode 0600, directory 0700).
  It is bound to the server url and redirect URI — change either and it reads as
  absent, so the next login registers afresh. Delete it, or `/logout`, to forget
  a login.

### Skills, agents, classifiers

- **`skills/`** — one dir per skill with `SKILL.md`. Installed skills are
  **copies** of `core-skills/` and `packages/*/skills/` that chief may edit.
- **`agents/`** — one `<name>.md` per subagent (frontmatter: `name`,
  `description`, optional `permission_groups`, `tools`, `deny_tools`, `model` (a
  profile or a model) and `effort`; body: its instructions), edited on the web page
  (Settings, Agents) or by hand. With neither groups nor `tools` it has the same
  permissions as the chat that starts it; with more than that chat has, each start
  needs the owner's card. See [EXTENDING.md](./EXTENDING.md#add-a-subagent). `general.md` is seeded from `core-agents/` and is the default a
  no-name spawn runs: edit it in place, or delete it to get core's back at the
  next boot.
- **`classifiers/`** — one `<name>.md` per classifier (format in
  `core-classifiers/README.md`). A wording the owner replaces or deletes on the Settings
  page is kept in `classifiers/kept/`, which chief doesn't read.

### The code dir

`packages/` holds the bundled packages; adding one needs the owner's explicit
approval, and the default home is the chief-packages repo. `backups/`
(gitignored) holds memory tar dumps and credential backups; the daemon never
writes it.

### `config.yaml` vs `config.default.yaml`

`config.default.yaml` is the tracked, heavily commented template, never read at
runtime except as the seed. `config.yaml` lives in the instance dir, so wizard
and agent edits never dirty the checkout. The tradeoff is that git can't roll a
bad config write back.

## The package registry — `registry_apply.py`

`data/installed.yaml` has shape `{name: {source: bundled|cloned}}` and is owned
exclusively by this module.

`load_installed()` is the single reader shared by boot, discovery, and verify.
Missing file → `{}`. A YAML error or non-mapping → **logged at ERROR** and `{}`.
The loud degradation is deliberate: an empty registry turns **every** package's
hooks off at once.

`apply()` is an idempotent read-modify-write that preserves other entries. CLI:
`python -m chief.registry_apply <name> [--source bundled|cloned] [--remove]`.
The sandboxed shell can't write the file, so from chat the agent edits it with
`edit_file`, which the owner approves.

**Half-install detection:** the hook loader warns when a package's skills landed
at `skills/<name>/SKILL.md` but no registry entry exists — the failure mode where
the package appears to work (skills answer) while its hooks never load.
