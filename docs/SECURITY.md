# SECURITY — trust, the gate, approvals, budget

Read this before changing anything that decides whether a tool runs. Nearly every
rule here is fail-closed on purpose, and several exist because a specific bug got
through once.

## The trust model in one paragraph

Trust is **identity-derived, and identity is decided by the adapter, not by a
central authority**. `sender == "owner"` is the only authorization decision in the
system. Three places mint it:

- `adapters/imessage.py` — owner when the sender of a 1:1 message matches a
  configured owner handle.
- `adapters/socket.py` — unconditional. The local Unix socket *is* the trust
  boundary.
- `web/app.py` — unconditional, gated only by the session cookie check. Its state-changing
  routes (the chat's settings panel under `/settings*` included) take JSON bodies,
  only as `application/json` (`Auth.guard`: else a 415), and are not behind any Origin
  check: the cookie is `SameSite=Strict`, so a cross-site page sends none of them, and a
  browser asks before it sends another origin's JSON. A change through the panel counts as the owner typing in that
  chat (`mark_owner_typed`), so it is not an agent's unasked chat.

Everything downstream trusts that string. If you add a channel, you are adding a
fourth place that can mint owner trust — treat it accordingly.

Five sender values matter (`adapters/base.py`, compared in `dispatch.py`). Code sets
them, never message text, and only the first three run a turn (`lead` only labels
saved mail, which a `system` wake reads):

| Sender | Who | Published to the bus | Answers a card | Counts as the owner's approval |
|---|---|---|---|---|
| `owner` | the owner, on a surface that proves it (above) | yes | yes | yes |
| `system` | chief's own wakes (monitor, cron, resume), a subagent's message to its parent, and a message from a session whose surface reaches a non-owner | no | no | no |
| `peer` | another session whose surface reaches only the owner (`policy.owner_audience`) | no | no | no |
| `lead` | a squad's leader, writing to its own member or mentioning it in the squad's group chat, a proxy, writing to a session it speaks for, or a session the owner has verified (`peers.trust.label_for`) | no | no | no: it shows what was asked for, within that task |
| anything else | a stranger, by raw handle; never runs a turn | yes | no | no |

`peer` means "not an outsider", not the owner's authority: its text may relay what
that session read, and its section tags are escaped like any non-owner text. An
iMessage handle spelled like one of these names is stored as `handle:<name>`.

### What `lead` can and cannot do

`lead` is the label of a message from a squad's leader to a member of that squad, from
a proxy to a session it speaks for, or from a verified session (`peers.trust.label_for`).
Code decides it when the message is sent, from who leads, speaks for or verifies the
session then: a former leader or proxy, a leader writing outside its squad, and a member
quoting the word are all `peer`.
A leader's post in the group chat is `lead` only for the members it mentions
(`@everyone` mentions all); the rest read the same post as `peer`.

- **It can** say what the session was asked to do. The auto-mode judge reads the last 5
  that the session has read as it reads a subagent's brief: they stand in for the owner's
  request, for that task only. Sending one raises no card. With auto mode on for its
  thread, a call that stores a `lead` message is judged first (`peers.trust.stores_as_lead`).
  Exactly these calls are judged: a `send_msg` any of whose recipients (`to`, `cc`, `bcc`)
  its sender labels `lead` (a verified session, a leader to its member, or a proxy to a
  session it speaks for); `squad` `create` or `add`
  with a `message`; `squad_task` `create` or `update` that sets a `name` or `description`,
  which is the text of its leader-labelled go mail; and `group_chat` with `text` from a
  verified session, a leader or a proxy. Not judged: a group chat read, a task's `finish` or
  `note` (its result is `peer`), `schedule` and `monitor` (their wakes are `system`), and a
  brief to a `sub:` subagent. One kind of task call is stricter: a leader's `create` or
  `update` that puts a name, description, note or assignee on a task of a member whose
  chat has other people in it (`SquadView.briefs_outside`) is judged, and with auto mode
  off cards the owner each time, as a `send_msg` there does. So are new words on a closed
  task of such a chat that has left the squad, which reads them if it is added back.
  Assigning such a member an existing task also puts its name, description and notes on
  the card and in the judge's input, whole; text too long for the judge cards the owner,
  and the call is refused if any of it changed before it ran. A tripped call of a leader or
  verified session cards the owner; a member's goes to its leader. That card is once-only
  (`gate.lead_rule`):
  "always" saves no rule, so the next such message is judged again. An approved entry,
  a saved rule or `"*"` still clears the call before the judge. A lead's call the judge
  stays silent on (auto mode off) is cleared only if core would allow it outright; a judge that breaks raises a card and stores nothing.
- **It cannot** answer an approval card, run a slash command, reach the bus as the owner,
  or cover anything it did not ask for. `never`, the floor and `gate.always_ask` apply to
  the session as before, and with auto mode off a call core would not allow outright still raises a card.
- **The judge never sees the leader's or proxy's chat**, only what it sent this session:
  one chat may direct many squads, and words meant for one must not pass as approval for another.
- **Only the owner verifies.** `/session verify` (or the chat's menu) makes a session's
  messages `lead` to every session it writes to. Only a session on the owner's own
  surfaces (`policy.owner_audience`) can be verified, and verifying also guards it: an
  unguard is refused while it is verified (`agent.manager.set_verified`). Main and the
  owner's own iMessage thread start verified (`persistence.settings.start_owner_threads`).
  Main stays so: nobody, the owner included, can unguard or unverify it, and every boot
  switches both back on.
- **Only the owner makes a proxy.** Agents can change one with the `session` and `squad`
  tools, which core allows outright, so the tools raise the owner's card themselves
  (`SquadProxies.ask_proxy`): no approved list, `"*"` or hook skips it. The one exception
  is a squad an agent creates with a new leader, whose proxy is the chat that asked.
  `squad create` with `lead_self=true` makes the caller its own leader and sends no
  message, so no judge sees that step; its later messages are judged under the squad's
  setting.
- **Only a squad's leader, or the session that made a chat that is not a squad member,
  can change its tools.** `session action=tools` (`agent/session_tools.py`) refuses a guarded chat
  and the reporting tools (`finish`, `squad_task`, `group_chat`, `send_msg`), which every
  owner's session keeps (`group_chat` except with members talk off, below). Each change is audited (`session_tools`) and the chat is told once.
  A give-back of a tool whose taker has lost its hold needs the caller to be offered
  that tool itself, and never goes to the session that made the caller. A take does not
  reach chats the session had already made: each copied its maker's holds when made.
  Showing MCP tools (`session action=mcp`), in its own session too, raises an owner approval
  card, as hiding them does (`agent/mcp_hide.py`); no card, no change, whoever asks.
- **Members talk off** (the owner's switch on the squad page; SUBSYSTEMS.md, Squads) cuts
  a squad's members off from each other. In code: `send_msg` and the `session` tool reach
  only the leader for a member (and `send_msg`, a session that messaged it first),
  `squad action=members` lists only it and the leader, it lists and changes only the
  schedules and monitors that wake itself, it can't watch web chats, its subagents get
  none of `session`, `schedule` or `monitor`, the squad has no group chat, the task board
  shows a member only its own tasks and nothing another assignee wrote, and a member's
  copy names no other recipient. A member also loses its card-free writes into the shared
  folder. Turning it off drops what is unread in the group chat and between members. An iMessage
  chat with someone else is a member only while it is off, and turning it on is refused
  while one is. Such a member's messages, stop notices and held calls reach the leader as
  untrusted text, and it keeps its own permission groups and its own auto mode setting (below).
  It wakes the leader, or keeps its running turn going, at most
  `squads.outside_wakes_per_hour` times an hour, counted in memory so a restart resets the
  count; its further mail waits for the leader's next wake, and a held call's notice is
  never held back.
  **An agent that adds one always raises the owner's card,** with or without a message:
  it says that others are in that chat and that the leader's messages will direct it, and
  shows the first message. Neither auto mode, `approved` nor `"*"` skips it. The owner's
  own `/squad add` or page needs none. **Such a member gets the squad's `Instructions.md`
  on every turn, like any other, and the people in its chat could talk it into repeating
  it, so nothing private belongs there.** The squad page says so while the squad has such
  a member; the card, `/squad add` and the page say it when one joins and the file has text.
  Its `<squad>` section leaves out the squad's name, repo and worktree, and tells it never to
  speak of the squad there; the leader's says that what it sends such a member may be
  repeated. **Both are rules in a prompt, not locks,** and the leader's key is still in its
  prompt and in the header of each message from the leader, since `send_msg` needs it.
  **The switch does not stop a schedule or monitor that a member aimed at another, or set on web
  chats, while talk was on: it keeps firing until deleted.** **It is not a wall.** A member with file tools
  or a shell can still read other chats' files, the shared folder and another member's
  branch (one with other people in its chat: the shared folder and the branch, and other
  chats' files only with `files: any`); only a text chat, which has neither, is closed. **That the leader
  passes nothing from one member to another is a rule in its prompt, not a lock:** it
  has read what its members wrote, and no card stands between it and a send.
- **Accepted by the owner:** if injected text gets past the screen and turns a leader, a
  proxy or a verified session, its messages carry that weight to every session it directs, where a `peer`'s
  would not. What
  still guards it: outside text is screened before the leader reads it, the judge is told
  that text a lead quotes from outside is still from outside, and floor calls always card.

## The non-owner output rule — `policy.owner_audience` (PRD #308)

Who *triggers* a turn and who *hears* it are separate questions. A thread's
audience is the owner only when `owner_audience(channel, thread, owner_handles)`
says so: `web`/`cli` unless its key names somebody (a phone number, an email address or a
group's id, `policy.is_address`), and any other thread, or one with such a key, only when
the key is an owner handle (the owner's 1:1). `session action=create` refuses a new
`web`/`cli` chat whose key names somebody else. Everything else — a stranger's 1:1, a
group, an unknown package channel — is a non-owner audience, and **nothing is
auto-sent there, whoever triggered the turn**: a peer message, a monitor or cron
wake, or the owner typing into that thread from the web cockpit. The dispatcher
runs such a turn *quiet*: no deltas, final text, notice, error reply or command
answer reaches the adapter; the hub frames still fire, so the cockpit (always the
owner) sees everything, and a notice (a bad settings file, a budget threshold)
goes to the owner's primary surface instead, naming the thread. The one exception
is the compaction notice, which only an open cockpit view of that thread shows.
Tool announcements are skipped there too, and on the owner's own iMessage thread
too, refusals included: it shows only approval cards,
since a text per tool call is noise on a phone
(`gate_surface.channel_announcer`). Reaching a non-owner always takes a
deliberate, gated tool call. The web cockpit's send-guard confirm still fires on
such a thread, now to say the reply stays in the cockpit.

**Cards in a non-owner thread** (`card_surface`) render only in the
cockpit (the hub tap, replayed by `/events` to a late watcher), and a one-line
pointer — "approval pending in thread X — answer in the web cockpit" — goes to the
owner's primary surface (`owner.primary_target`: their iMessage thread,
else `web:main`). The pointer is best effort; a send failure is logged.

**Every direct `adapter.send` outside the dispatcher checks the audience too.**
Texts held while chief's desktop was closed are checked again as they are sent
(`adapters/imessage.py`), since the owner's handles may have changed.
The post-reboot restart notice (`entrypoint.report_restart`) goes to the
requesting thread only when it is an owner thread; a restart asked for from a
non-owner thread is reported on the primary surface instead, naming the thread —
its text carries a model-authored rationale. An MCP login link
(`boot/mcp.build_broker`) is held to the same rule: asked for in a
non-owner thread, it goes to the primary surface, naming the thread.

## The gate — `gate.py` (decides), `gate_cards.py` (cards), `gate_policy.py` (the lists), `gate_text.py` (what it says)

**The lists gate by tool name unless a tool has a scope; the core rules
(`gate_rules.py`) also read a few arguments** — a file tool's `path` and
`send_msg`'s `to`. A tool approved once with "always" and no
`gate.always_scope` entry is approved for every argument it will ever receive,
short of the safety floor below, and no `pre_tool` hook sees it again — except a
`shell` call that needs the network, which is gated again (step 9).

A `write_file` / `edit_file` path is resolved **once**, before any of this
(`CoreRules.pin`): the card shows, the audit records and the tool writes that
resolved path, and the tool follows no symlink when it opens it
(`tools/nofollow.py`). The offline shell runs ungated, so it could otherwise
swap a link in between the check and the write. `read_file` and `edit_file`
open the same way after their `secrets/` check. Any new code that checks a
path the shell can write and then opens it must do the same, resolving with
`real_path`: 3.12's `Path.resolve` raises on a symlink loop the shell planted.

`GatedTools.dispatch` decides in strict order:

1. **Unknown tool name** → record `unknown_tool`, pass through to the registry for
   a helpful error. **A hallucinated name must never raise a card**, and must
   never be able to persist an "always" for a tool that doesn't exist.
2. **`never`** → an error *string* to the model, not an exception; the turn
   continues and the model sees the denial. It beats everything below, packages
   included. A `send_msg` that members talk off forbids (`peers.trust.send_refusal`) is
   refused here too (`core:refused`), with no card, hook or judge: a card would show which
   names exist and ask about a send the router refuses whatever the owner says. A file
   write the chat may not make (`boot/reach.py`, "Files a chat can reach" below) is
   refused here for the same reasons.
3. **Owner-only** → always a card. No list or hook can skip it, and "always"
   runs that one call and saves no rule; the card says so. The sources:
   - **The safety floor** (`floor+card:<answer>`): `write_file` / `edit_file` on
     the code checkout, `config.yaml` (all of it: gate rules, sandbox, blocked
     paths, `command:`, MCP servers and their `include_tools` / `exclude_tools`),
     the classifiers, the package dirs, `packages_dir`, the "always" file, the
     config history, the audit log, `data/installed.yaml`, auto mode's state,
     the instance's whole `.git` (#372), each session's `Settings.yaml` and
     `Instructions.md` under `data/sessions/`, each squad's `Instructions.md` under `squads/`, `data/memory/Soul.md` and
     `data/memory/Instructions.md`, the agent files in `agents/`, `data/state/` (the database and
     the in-flight record), and the code the daemon runs
     from the instance. The paths are the shell's read-only list
     (`boot/walls.py`), compared by identity as well as by text, so the
     sandboxed shell cannot write them either; the file tools hit the floor.
   - **An agent with more than its chat** (`elevated_agent+card:<answer>`,
     `subagents.SpawnChecks.card`): a `spawn_agent` whose agent file would give the run
     tools the chat isn't offered raises a card only the owner can answer, once per run.
     The run gets the chat's tools plus the ones the card listed, whatever the file or
     its groups say by then. A parent's later `send_msg` to such a run gives it new work,
     so it raises the same card, showing the message.
   - **A suggested change to Soul.md or the global Instructions.md**
     (`suggest_change+card:<answer>`, `agent/suggest.py`): the card shows the old and
     new text, and the approved call writes only over the old one. No hook, saved rule
     or squad leader answers it. The one exception is Soul's rule
     `suggest_change(soul)`, which "always" saves: it clears a suggestion (`core:allow`)
     only in a chat where the owner is the only person and no cut-off squad member
     asks, and other chats' cards offer no "always". The Instructions card never does.
     Subagents don't have the tool. Both files are on the floor (above).
     A chat's `ask` rule, unusable settings or `gate.always_ask` raise this same card,
     with no "always". The owner edits both files directly on the Settings page, behind
     the web password, with no card.
   - **A suggested agent** (`suggest_agent+card:<answer>`, `subagents/suggest.py`):
     the card shows the whole agent, and the old value of each field a change
     replaces. The approved call writes only over the file the card was made from. No
     hook, saved rule or squad leader answers it, it has no "always", and subagents
     don't have the tool. `agents/` is on the floor and read-only to the shell, so a
     file tool's write there is the owner's card too.
   - **`gate.always_ask`** (`always_ask+card:<answer>`): tools listed in config,
     over `"*"` and saved rules. Editing the list is a floor call.
   - **This chat's `ask` rules** (`Settings.yaml`), and every call of a chat whose
     settings file cannot be used: a matching call cards before the lists and hooks,
     once only, and no hook clears it.
   - **A `schedule` or `monitor` that ties two chats together**
     (`cross_chat_timer+card:<answer>`, `agent/cross_chat_card.py`): creating one for
     another chat, or retargeting one, when people other than the owner are in the calling
     chat, the chat it would wake or the chat it wakes now; and creating a `monitor` for a
     chat with other people in it, unless `scope_thread` is that chat. The card is never
     held for a squad's leader. A schedule for its own chat, and either tool between chats
     of the owner's alone, needs none, nor does a monitor that wakes the owner's own chat
     about any other. This rule comes before the others here.

   Any card for a retarget, whatever rule raised it, shows what the row holds (`stored`):
   its prompt or match, and the chat it wakes. The calling chat is not shown that, and an
   approved retarget cards again if the row changed before the owner answered. A retarget
   that carries any other argument is refused, as the card would show it.

   Then, where other people write in the chat, a file write **outside its own folders**
   is carded (`outside`): only the chat's own `change files in "<folder>"` rule clears it
   (`here:<rule>`), and none of the steps below.
4. **Allowed outright** (`core:allow`, no hook): `shell` while sandboxed (it then
   has no network and cannot write the floor), `session`, `schedule` and `monitor` (once past
   the card for another chat, above), `chat_setup` (its `start` always raises an owner card
   of its own; a session whose chat reaches anyone but the owner, or a subagent, has
   neither action), and
   `squad` / `group_chat` / `squad_task` (`peers.trust.LEAD_CAPABLE_TOOLS`) unless the call
   is one of the judged calls above while auto mode is on for its thread, or a task call
   for a member whose chat has other people in it.
   `squad` (whose `escalate` only raises an owner card); `squad_task`'s wakes are `lead`
   and its results `peer` (SUBSYSTEMS.md, the task board),
   `finish` (a temporary squad session's own end, whose result reaches only its leader
   and those waiting on its tasks),
   the tools of the MCP server named `exa`
   (judged by which server registered the tool, never by its name; adding or
   renaming a server is a floor change), `send_msg` to owner handles only (every `to`,
   `cc` and `bcc` is an owner handle) or between threads that all reach only the owner,
   `bcc` included (`gate_rules.messages_owner`, `peers.trust.between_owner_threads`;
   never to a `sub:` target, whose messages extend a judged brief, nor a `lead` message
   while auto mode is on for the sender), `text_owner`
   (it reaches only the owner, and refuses a non-owner thread or a subagent), and
   `write_file` / `edit_file` on housekeeping: `data/memory/` (but for `Soul.md` and
   `Instructions.md`, which are on the floor), `skills/`
   and `data/contacts.yaml`, never `secrets/`,
   `shell.blocked_paths` or the instance's `.git`. A session in a squad may also
   write in its own squad's shared folder, `data/squads/<squad key>/`
   (`squads/shared.py`; a symlink in place of the folder widens nothing), but not a
   member, or its subagent, while its squad's members talk is off. A squad
   member's (or its subagent's) file write in **its own git worktree** is allowed
   too while the shell is sandboxed (`CoreRules.writes_into`), since its shell can
   write there anyway; in another member's worktree it is judged. A write
   anywhere else is gray. `data/sessions/` is not housekeeping either: an agent
   write there is judged, and a session's own files are on the floor (above). An
   unsandboxed shell is gated like any tool.
   `squad` raises its own owner cards for the risky steps (SUBSYSTEMS.md, Squads),
   and neither `approved` nor `"*"` skips them.
5. **Approved** (`list:approved`, no hook) — `"*"` or an exact name in
   `approved` (neither covers a tool in `gate.always_scope`, nor `send_msg` or `reply`
   in a chat with other people), or `CORE_APPROVED`: a hard-coded set, approved by core
   rather than by config: the MCP OAuth tools `server_login` and
   `server_login_complete`, which only hand the owner a login link or take back
   what the owner pasted (see "MCP OAuth" below), `withdraw_approval`, which
   only cancels chief's own pending request, `rollback`, which restores
   instance files from their history without a card (#360) but never the
   read-only files below (`config.yaml`, the classifiers, the packages, the gate
   lists; #372), and `update`, which only switches core to a release tag of
   `update.source` and fetches `packages_repo` (#363, #568; both keys live in
   `config.yaml`, so only the owner sets them, and no argument names an address),
   and `reload`, which asks with its own card (below)
6. **`read_only`** → runs (`read_only`). Then a **scoped rule** (`rule:<rule>`):
   a tool in `gate.always_scope` runs when the rule rendered from this call is
   in `approved`.
   A chat's `allow` rule (`here:<rule>`) clears the call the same way, before the hooks.
   A judged lead call gets the hooks first, and that rule clears it only once they abstain.
7. **`pre_tool` hooks** (`hooks/pretool.py`) — only what is left. ALLOW runs it
   (`hook:<pkg>:allow`), DENY refuses it with `hook_denied` (`hook:<pkg>:deny`;
   its announce suffix names the package), ASK cards it
   (`hook:<pkg>:ask+card:<answer>`). Strictest verdict wins; a raising or slow
   hook is ASK. A hook may return a reason with its verdict (`Ruling`): it is
   shown on the card (last line of the text, the web card's note, never among
   the arguments) and told to the agent. The audit does not record it.
8. **Nothing decided** → approval card.
9. **Network for `shell`** (#364). The shell has no network. The tool returns
   `NeedsNetwork` (a `str` subclass model output can't forge) in two cases: the
   command starts, in any segment and past any assignments and shell keywords
   (`if`, `do`, `!`, …), with a known network command (never run offline), or
   it fails offline with a network-error signature
   (`tools/shell/network.py`; `shell.network_commands` / `network_errors` add to
   both lists). A here-document's text is not read as commands, unless a shell on its line
   reads it or it holds a substitution the shell runs. A command missed that way still
   meets the walls. A card for the network alone saves no "always" when a part of the
   command, read in full, names an app. The
   known commands that make another app act are `imsg send`,
   `osascript`, `open`, `shortcuts run` and `automator`; `imsg chats`, `history`
   and `search` are not listed. `launchctl` is not listed either: the wall
   refuses job creation in every profile, so a grant could not help.
   On macOS 26.5.2, `imsg chats` reads offline without a refusal, so reads stay
   card-free. An offline Apple event is refused as Finder not running (`-600`)
   or as a privilege violation (`-10004`), and an offline `open` fails with
   LaunchServices error `-54`; these signatures hold the call for the gate. macOS's own Apple event permission refusal
   (`-1743`) is not a network signature, since a network grant cannot fix it. A
   granted Apple event has not been seen to work: Terminal on the test Mac has no
   Automation permission. A known command is matched by its program's
   name, so `/usr/bin/osascript` is recognised, but a path-form program never
   matches a `shell:` rule, so it gets a hook or card only. That holds for a
   shell allowed outright (step 4) too. Saved `shell:` rules for **every** part
   of the command grant it (`network:rule`).
   A saved rule names what a part runs, with the runner's own options left out:
   `uv run pytest` for `uv run --frozen pytest -x`, `uv run --project x pytest`
   keeps the project, and `npx`, `uvx`, `npm exec`, `npm run <script>`,
   `python -m <module>` and a script path name what they run. No "always" is
   offered, so the card allows that one run only, for a part that is a wrapper
   (`env`, `timeout`, `sudo`, `doas`, `xargs`…); `uv`, `npm` or `git` followed by
   an option (`uv --project x run`, `git -C x push`); any option of `npx`, `uvx`,
   `npm exec` or an interpreter; code given to `sh -c`, `python -c` and the like;
   `npm run` with no script; or a part the shell cannot read. A builtin (`cd`,
   `echo`, `true`…) needs no rule unless a `<` or `>` is in it. Rules saved before
   this change still count: an old `shell: uv` still covers its commands.
   `/approvals rules` lists the saved shell rules and marks the broad ones, a
   single word or a runner with nothing after it (`shell: uv run`).
   Otherwise the gate asks the `pre_tool` hooks
   (`network:hook:<pkg>:<verdict>`), else raises a network card
   (`network:card:<answer>`). **Tool names in `approved`, `"*"` included, never
   cover network**; ❤️ on that card saves one `shell:` rule per part. An owner who already approved
   the call on its own card has seen the command, so that approval covers it
   (`network:owner-card`). On a Mac a grant opens other apps only where the question
   said so: a command says it itself if every part of it is a known app command. Any other
   run that turns out to want an app is asked about again, on a card that says that and
   without asking the hooks, which would see the same command as before. "Always" on such a card saves an
   `apps: …` rule, which covers the network too; a `shell: …` rule opens apps only for a
   part that is itself one of those above. A granted run is one-shot: a fresh shell in the
   directory captured when the call was made, without the thread's exports.
   A command caught after failing runs twice, and what its offline run did
   stays done even if the network is then refused. The chat's own permission is asked
   first, and can refuse or give the network without a card (below).

Calls that run without a card are announced (except on
iMessage and web, where the live steps show them). A card is
deliberately *not* announced — it already shows the call, and a second line
would double it. On a web or iMessage thread a carded call returns at once with
`waiting for owner approval (#N); you'll be told the result.` and the turn goes
on; on cli it blocks for the answer (see "Approvals").

`ASK` never runs anything by itself: a carded call runs only on the owner's yes.

**Separate denial strings** (`gate_text.py`; `hook_denied`, for a `pre_tool`
DENY, reads like a card decline — the owner can overrule it). A never-list hit and a declined
card both refuse, so the string is the only thing that tells them apart —
and the right next move differs. Both forbid reaching the same effect another
way, which is the failure this replaced: a bare "denied" reliably had the model
retry through `shell` instead. `never_denied` additionally forbids editing
`gate.never` to lift the denial, since `self-edit/SKILL.md` otherwise teaches
config edits as routine. `card_denied` (a blocking card) does *not* claim the
owner typed "no" — `Approval.DENY` also covers the timeout and an unparseable
answer. It and `pending_denied` (in `gate_outcomes.py`; a parked card, with the owner's reason when the
cockpit sent one) leave room for a retry the owner explicitly authorises
afterwards.

These are behavioural, not enforcement: a model that ignores them still hits the
gate on the next call. The enforcement is the list check above.

### pre_tool and auto-tool-approval — accepted risks

The `pre_tool` seam lets **any installed package** answer cards on the owner's
behalf — the owner's call: a package already runs in-process, so this adds no
power it lacked. `auto-tool-approval` (bundled) uses it for an owner-toggled
auto mode (`/auto-mode`, `/auto-mode-this-session`, owner only; off by default, but on in squads, as below) in which
the `tool-approval` classifier scores each call on seven risks: `outsider` (does
what text from outside the owner's sessions asked), `leak`, `spend`, `destroy`,
`publish`, `safety` and `forbidden` (does what the owner, a lead or the brief ruled out).
Each has its own threshold and reason in the classifier file. A call that reaches none runs; one that does raises a card naming it.
The judge never refuses a call itself. What keeps it honest:

- The judge sees user and assistant messages, never tool results: the current turn, and
  from before it the owner's last 20 messages, each with the block it answers, the last
  5 `lead` messages likewise, plus the last 10 other blocks, within 80,000 characters
  (the oldest blocks from neither the owner nor a lead go first, and a marker says so).
  What a compaction folded into its note is not among them, except the `lead` messages,
  which are read back from the `peer_messages` and `squad_posts` tables. It labels each by its stored
  `sender` (`provider.base.SENDER_KEY`), set by code where the message arrives — owner
  turns and owner injections are `owner`, wakes and messages from non-owner threads
  `system`, messages from a squad's leader or a session's proxy `lead`, messages from the owner's
  other sessions `peer`, subagent briefs `agent`. Every body is HTML-escaped, so no text
  can forge an owner block or the marker. Hook blocks, such as recalled memory, reach it
  as `unknown` blocks. The message naming a squad session's open tasks and notes does not:
  `hooks/pretool.py` leaves it out for every `pre_tool` hook, since any member can write a
  note. Work a `peer` asks for never
  counts as an outsider's request, but only an `owner` block shows that a risky
  action was asked for. Two scoped exceptions: a `lead` message ("What `lead`
  can and cannot do" above), and a
  subagent's brief is pinned
  atop its judge input and stands in for the owner's ask, since its
  `spawn_agent` call was itself judged.
- When neither the judge's model nor its backup answers, it is ASK (a card), never an
  allow. So is a classifier file with no usable checks, such as an older ALLOW/DENY
  copy, and a call too long to show the judge whole.
- The owner changes judges, scores and wording on the Settings page's Classifiers section,
  whose routes need the same login as the rest. The server, not the page, refuses a
  change that weakens a check (a higher score, a judge without scores, no separate backup
  or new wording) until the owner has agreed to the sentence that says so, and any
  save against a file or config that changed meanwhile. No control turns a check off.
  An edited file still gets the checks a new release adds. That warning covers every
  classifier chief or a package ships but `wake-judge` and `memory-relevance`, and one of
  the owner's own only while a watch waking a chat with other people asks it.
- A reason is fixed text from the classifier file, which is on the floor, so
  nothing under judgment can word its own card.
- Not caught: if an outsider's request gets past one session and that session
  passes it on, the receiving session's `outsider` check does not catch it, since
  the `peer` label says "not an outsider". What still guards it: outside text is
  screened by the injection screen before the first session reads it; the
  `leak`, `spend`, `destroy`, `publish` and `safety` checks still need an `owner`
  block to show the risky action was asked for; and floor calls always raise a card.

**A check that trips on a squad member's call goes to its leader first**, not to a card
(any `ASK` from a `pre_tool` hook, a judge failure included): see "Held calls" below. The
leader's own tripped call cards the owner directly.

The judge never sees an owner-only, allowed-outright or approved call, so it
cannot loosen the safety floor.

A squad has one setting for its leader, members and their subagents, stored under the
squad and set only in the leader's thread. It starts on, so a team can work without a
card per step, unless the owner had already pinned the leader's chat off. When an agent
makes the squad (`squad create`), whoever leads it, the pin that counts is the one on
the agent's chat; a chat already in a squad cannot make one. `squads.origin` names the
chat or leader whose pin counts. The setting is copied to the squad once, as it is made,
so a later change of leader or of that chat's pin never changes it. If that copy fails,
or chief stops between saving the squad and making it, the squad starts off, whoever
made it. So does a squad made before the package was installed.
When a new squad's setting is off or the package is missing, `/squad new` and the page
warn the owner, and `squad create` tells the agent to. `/auto-mode off` leaves squads
alone and says so; `/auto-mode off override` turns them off too.

**A member whose chat has someone other than the owner in it keeps its own setting**, also
for its subagents: its own pin, else the global switch, as in no squad (`SquadSeat.outside`).
The squad's setting, on by default, would send its `reply` to that person with no card
while the owner has auto mode off.

Any other member follows the squad's setting, not its own. So when an agent adds an existing chat
that the owner pinned off (`/auto-mode-this-session off`), the owner gets a card first,
which neither `approved` nor `"*"` skips. The package says which chats those are through
the `keeps_cards` hook; one that fails counts as yes. No other add raises this card: a
new session, a chat with no pin or pinned on, or the owner's own `/squad add`. A chat with
other people in it raises its own card instead ("Members talk off", above).

Accepted by the owner, not defended: in auto
mode the judge alone decides what is left, restart and sends to other people
included, and it leans to running: only a score at or over a check's threshold
raises a card. "Always" on such a card saves the usual rule, and calls that
rule covers skip the judge from then on (not a `lead` message: see "What `lead` can
and cannot do"). **The floor covers `write_file` / `edit_file` and the sandboxed
shell, not every route**: an MCP or package tool that writes files is not
path-checked, and the rest of `data/` stays writable by the shell (see "What
the walls leave open"). An unsandboxed shell is carded or judged by command,
not by path. Put
anything that must never run unasked in `gate.never`, or in `gate.always_ask`
to be asked every time. The model that judges (TypeSafe, when that is `jev`)
receives the owner's recent messages, the call's arguments, and the session name (an
iMessage one can be a contact's handle).

**Decision records** (`decision_records.py`). For a week chief keeps one file
per judged call in `data/hooks/auto-tool-approval/records/`: time, session,
subagent, tool, arguments, the judge's exact input (so the owner's and others'
messages in it), each check's score and threshold, what tripped and who
answered. INSTALL.md has the report that reads them and how to delete them at
once (`rm -f ~/.chief/data/hooks/auto-tool-approval/records/*`; keep the folder,
which the sandbox masks). The daemon sweeps hourly and at boot, whether or not
auto mode is on or the package installed. The folder is 0700 and each file 0600.
`boot/walls.prepare_hidden` hides it from the sandboxed shell like `secrets/`;
`read_file`, `edit_file` and `write_file` refuse it (the last two after the floor
card); instance history never commits it. Recording is after the judge's answer
and a failed write is only logged. Not covered: an unsandboxed shell, and MCP or
package tools that read files.

### read_only is a narrow promise

`ToolSpec.read_only` means "a pure read — no filesystem write, network, state, or
send". Core runs such a tool with no card or hook. Exactly three tools set
it today: `load_skill`, `read_file`, `approval_result`. `model_tools.py` leaves it False on
purpose and comments why — it is gray by construction, so the gate should ask.

Setting `read_only=True` on a tool is a security change. Treat it as one.

### Persisting "always"

"Always everywhere" adds a rule to the live set on `GatePolicy` and to
`gate.approved` in `config.yaml` (grammar: docs/CONFIG.md). "Always here" (typed
`always` or `always here`, or ❤️ on iMessage) adds it to the chat's own `allow` list in its
`Settings.yaml`, which the gate reads only for that chat. A member's card, shown
in its leader's chat, saves to the member's chat. A save that would leave the
file unreadable (over 8000 chars) is refused, and the call runs once with a
notice to tell the owner. Config rules are global,
readable and on the floor: chief changing them is a floor card, and so is an agent
file-tool write to a `Settings.yaml`. They exist for convenience, not as a security
boundary.

Cards from a chat with other people offer only "Always here", never "Always
everywhere". A broad approval (`"*"`, or a bare `send_msg` or `reply` in
`gate.approved`) does not skip a send's card there. A `reply` skips it only on that
chat's own "Always here", a `send_msg` only on a rule naming its recipients, and either
when a `pre_tool` hook (auto mode's judge) allows it.

A `send_msg` from such a chat to one of the owner's chats always asks: a hook can refuse
it but not allow it (`peers.trust.owner_send_rule`), so an outsider can't talk its way
past the judge into a chat with more tools. An "always" for those very recipients clears
it, and so does setting Message another chat to On there (`tools: {unasked: [send_msg]}`;
in `on` it is only offered, as in releases before that entry), for a send that reaches only
the owner's chats. A hook can still refuse such a send, but no longer ask about it. A
chat it makes doesn't copy that On. The entry stays when the group with the tool goes,
shown as changed there, and both pages ask before a group brings the tool back. A thread
chief doesn't know counts as the owner's.

- **Networked shell** saves `shell: <program> <subcommand>` per part, split on
  `;`, `&&`, `||`, `|` and `&`, offline parts such as `cd` included: otherwise
  an approved `git push` would carry `python3 x.py` onto the network with it.
- **Ask rules match loosely, allow rules exactly.** A `shell: git push` ask card
  also covers `git -C . push`, `sh -c 'git push'` and `/usr/bin/git push`, and
  `send_msg(to="x")` covers any send that reaches `x`: an ask catches the usual
  ways of writing its command and may card more than it names. A script file,
  an alias or an encoded command can still hide what runs; plain `shell` in
  `ask` cards every command. An allow must name the command's words as they are
  (`git -C . push` is not cleared by `shell: git push`).
- **A command that can't be read** (`$(…)`, backticks, `<(…)`, unbalanced
  quotes, a redirect or variable where the program goes) matches no rule and
  saves none; it goes to the `pre_tool` hooks, else a card. A chat with any
  `shell: …` "ask" rule cards it at once, once only, and no hook clears that card. So does
  a command that expands or globs (`$`, `{`, `*`, `?`, `[`) outside quotes and links, since
  its words are not in the text. A `$` counts in quotes too.
- **So is one whose words don't settle the program**: a path (`./git` can be a
  file chief wrote), an assignment anywhere before a program (`PATH=. curl`,
  `GIT_SSH_COMMAND=… git push`), or a builtin that sets variables or rebinds
  names (`export`, `for`, `read`, `source`, `eval`, `hash`, …).
- **Accepted gap:** a wrapper is its own program. A `shell: sh` or `shell: env`
  rule permits whatever the wrapper is given.
- **Owner-only calls save nothing** (floor, `gate.always_ask`, and a card the judge
  raises on a `lead` message).
- **A rule is saved before it applies.** If the config or the chat's file cannot be
  written, no rule is added to the live set; the call still runs once, and its
  result says the rule was not saved.
- **Scoped tools** (`gate.always_scope`) save the named arguments' values, or
  what a package's `scope` hook answers. Core scopes `send_msg` to `to`, `cc`
  and `bcc` unless config names it, so "always" covers only the recipients the
  send names, copies included, and the card says so. A hook that fails, times out or gives
  no value matches nothing and saves nothing. The hook is read again after the
  card: if the value moved (the page navigated), the call does not run, a new
  card is raised, and the audit records `scope:changed`.

`data/gate_approved.json` is where answers used to be saved. It is still read,
so old bare-name approvals stand for unscoped tools, and never written.

### Scope gotcha

`GatedTools` is per-session, but `policy`, `audit`, and `approvals` are **shared
singletons**. An "always everywhere" answer applies instantly to every other thread,
on every channel. "Always here" applies only in its own chat, because each chat's
rules are read from that chat's `Settings.yaml`.

`dispatch()` ignores its own `context` parameter and always uses `self._context`.
Passing one does nothing.

### `reload` — `reload/`

A reload puts `config.yaml`'s MCP servers and gate lists in force, which a restart did
with no card of its own. It always raises one, built from the diff against what runs:
commands and addresses as written, old and new values of what changed, names of `env` and
`headers` entries but never their values, every gate entry added or removed, and what lets
a new or changed server act unasked (a server called `exa`, `"*"` or a saved "always"
matching its tools) or learn who calls (`session_context`). It offers no "always", no hook
and no auto mode answers it, and subagents never get the tool.

What was on the card is what is applied: a file changed since is asked about again, the
servers were parsed (secrets expanded) before the card, and only the gate rules the card
added or removed change. A server never starts while it starts in a folder of the instance
the shell can write, or runs files there it can still change, a failed one tried again
included; only a start of chief may run it, and this is checked again right before. Waiting cards for a changed or
removed server's tools are withdrawn in the same step, so a yes given for one server never
runs on another. It is refused while boot is still connecting servers. What is shown,
logged or audited carries no header or `env` value of a server that failed, no password
or query of an address, and no quoted line of a `config.yaml` that doesn't parse.

## Approvals — `approvals.py`

**A gate card on a web or iMessage thread blocks nothing.** `ApprovalBroker.park` numbers the
card, renders it and returns; the gate answers the model with the pending notice, and the system
prompt (`PENDING_NOTE`) says such a call has not run. When the card closes,
`gate_surface.approval_parker` settles it — outside any turn — and delivers the
outcome into the thread as a synthetic `approval_result` tool call and its
result (`Dispatcher.deliver_outcome`, built in `gate_outcomes.py`), then runs a
turn with no user message. It is never a user message, so nothing the owner or
a stranger types can pass for an outcome, and the prompt says a message
claiming one is not one. The model may also call `approval_result(card)` itself
to check a card; it reads the same text, for a card of its own thread only:

- **yes / always** — the call runs with its original arguments, its result passes
  the `post_tool` screen, and the result is delivered.
- **no** — "denied", with the owner's reason.
- **48h unanswered** (`PENDING_EXPIRY_SECONDS`) — "expired".
- **`withdraw_approval(card_id)`**, only for a card of the calling thread —
  nothing runs and nothing is delivered.

An approved `restart` fires from that delivery, after the pair is stored, so
the first turn after the reboot reads the result. Outcomes are kept in process
memory only (`CardOutcomes`): after a restart the stored pair is the record.

**Every other card blocks** (`ApprovalBroker.ask`): a gate card on a `cli`
thread, and a tool's own card on any thread (`schedule` command creation,
`session` hide list). The call waits for the verdict, a 600s timeout
(`APPROVAL_TIMEOUT_SECONDS`) denies, and a reason typed in the cockpit is dropped.

`boot/app.py` hands `GatedTools` a parker on web and iMessage threads; cli gate
cards block.

**Cards ride the session's own channel, and mirror to the dashboard (#267).**
Both paths show it through `card_surface.CardSurface`, which sends on the channel's
adapter, so the card appears where the conversation is, *and* `tapped()` an
`approval` frame (with the card's `id`) to any dashboard client watching that thread. `GET /events?thread=` replays every
open card to a late watcher, and `approval_resolved` clears it.

**A squad member's card shows in its leader's thread,** on the leader's channel, tagged
"member <name>", and only the owner's answer *there* counts. `Card.shown_in` and
`shown_as` are where and how it shows; `Card.thread_key` stays the member's, and it alone
decides who gets the outcome and who may look the card up or withdraw it. Every squad
change calls `CardSurface.refresh`, which moves open cards to the new leader, or back to a
member that left. An iMessage already sent can't be recalled: a tapback on the old copy
does nothing.

**A session with a proxy has its cards in the proxy's thread,** tagged "session <name>", or
"member <name>" for a member of the squad it leads. The rules are the same, and a proxy
change moves open cards too. The proxy's agent never sees them and can't answer or
escalate. If the proxy no longer reaches only the owner (a handle taken out of
`config.yaml`), the cards show as if there were none (`place` in `boot/squads.py`).

**Held calls.** When a `pre_tool` hook asks for a card on a member's (or its subagent's)
call, the gate parks the card with a notice, and `CardSurface` holds it (`Card.held`): the
member reads why and that its leader was notified, and the leader gets a message from
chief (`gate_held.py`) with the number, the call and the reason, and, for a call that
asks for network access, that it does and the folder it would run in. The owner sees
nothing, and no answer closes a held card, `/approve` and `yes N` included. The leader
messages the member another way, or calls `squad` `escalate` with the number and an
optional note.
Escalating turns it into an ordinary card with the reason and note, under the same number;
a yes runs the original arguments. **The leader never approves**: `escalate` can only put
the question to the owner, and only the member's current leader may call it. The card's
note is the leader's own text, marked `leader's note:` and kept apart from the arguments.
If the card can't be sent, the call stays held, so the leader can escalate it again.
A held call expires after 48h (the member and the leader are told); escalating restarts
the clock. If the member leaves, is promoted, or its squad is deleted, the call becomes an
owner card in its own thread; a new leader is told of the calls already held. The floor,
`gate.always_ask` and calls no hook ruled on (auto mode off) are never held. Only a
squad member's call is ever held (`Elsewhere.leader`): that a session's cards show in its
proxy's thread holds nothing.

**First answer wins.** The cockpit's buttons `POST /approve {id, answer,
reason}`, which answers that card. Elsewhere, **ordinary text never answers a
card** — not even a bare "yes"; it runs a turn. Every card lists its answers as
`<word> N`, built by the code that writes its question. What does answer:

- **`yes N` / `no N` / `always N` / `always everywhere N`** (`#N` too), on the thread
  the card shows in. `always N` is "Always here" (or "Always in <member>" on a member's card). Every
  card shows its number.
- **A tapback** on the card (iMessage): 👍 once, ❤️ always (only in the chat that
  asked), 👎 deny. ❤️ on a floor
  card counts as once, and the card says so.
- **A threaded reply** to the card (iMessage): `yes`/`always` approve; any other
  text denies, with that text as the reason.

In Main on the web, `/approvals` shows every open, unheld card as that same card, so
the owner's button press answers it through the same route. The command itself answers
nothing, since it can arrive as a SYSTEM message the agent wrote. "Always" saves for
the card's own chat, never Main.

A tapback or reply names its card by guid; the adapter reads that row from
`chat.db` and matches its text against the thread's open cards, so a card whose
stored text differs from what was sent is answerable only by number. Text typed
in the web cockpit, on any thread, never answers one (`Message.from_cockpit`). A
second answer is a no-op (the route reports 409).

**Storage: the `open_cards` table.** Every open card is a row. A blocking card's row
goes when the card closes: its call is still unanswered in the transcript, so a restart
marks it interrupted. A parked card's row stays until its outcome is stored in the
transcript, and the commit that stores the outcome deletes it. A restart does not drop an open row: the next boot tells the session what
the row shows — "approved #N" with its result unknown (it may have partly run, or
finished), "denied #N", or that the call did not run — and forgets it. A row whose outcome was stored is never told again,
even when the process stopped before that turn ended. An approved call is never run
again at boot. The owner's answer is saved before the call runs. If it cannot be
saved, the call does not run, the card closes as unsaved, and the session is told it
did not run and can be asked again; if that outcome is not stored either before chief
stops, the row stays and the next boot says the call did not run.

Fail-closed: an unparseable answer denies, a timeout or expiry never runs the
call, and a card that cannot be sent is dropped and the call fails.

`_ALWAYS_ANSWERS` is checked **before** `_YES_ANSWERS` so "always" wins rather than
matching as a plain yes. That ordering is load-bearing.

**Only the owner answers a card.** `Dispatcher.resolve_approval` returns False
unless `message.sender == "owner"`, on every path (dispatcher and the iMessage poll
stage), so a stranger's "yes" in their own thread — or a group's — never approves
anything. The cockpit `/approve` answers the broker directly.

**Subagent cards** key on the *parent's* thread, and show where its cards do (the run's
`ToolContext` is the parent's, plus `subagent=<id>`), following the rule above when
the parent thread is non-owner. Under a web parent the call parks and its outcome
is delivered to the parent thread, the subagent not waiting for it; elsewhere the
subagent blocks on the card.

**Careful with `resolve`:** it returns `True` only when it actually consumed the
message — and `True` means *no turn runs*. Make it over-match and owner messages
get silently swallowed. A closed card leaves the broker at once, so a second
answer falls through into a normal turn.

### The deadlock this module exists to avoid

A turn blocked on an asked card holds the session lock. So the answer must be consumed
*before* the dispatcher starts a turn — `Dispatcher.handle` calls
`resolve_approval` as its very first statement, ahead of the stranger check and
commands. On a channel with a serialized per-thread worker (iMessage), it must
additionally happen at poll stage **before enqueuing the row**, or the answer
queues behind the very turn it would unblock.

## Chats with other people — tools (`tool_sets.py`, `settings_routes.py`)

A chat whose audience is not the owner has no owner-only floor on its tools. What it is
offered is the chat's `tools` block: `set` names one or more permission groups (`texting`
unless the owner names another; CONFIG.md, "Permission groups"), `on` adds tools and `off` removes them,
one tool or a whole MCP server (`server:<name>`) at a time.
Setting a tool to On or to Ask in the panel puts it in `on` if no group gives it, so a
group's tool goes with the group; Ask also saves its `ask` rule, so each call is carded.

A group only offers tools, it approves nothing: the gate still judges every call, and
`gate.never` refuses its calls whatever a group says. Groups add up, so a group's `deny`
does not hold against another group, but `off` holds against all of them. `send_msg` has
no path of its own here: the group decides it (`texting` has it), and the gate asks per
recipient, always when it goes to one of the owner's chats (Persisting "always", above).
A bad `tools` block, or groups none of which can be used, offers such a chat nothing. One
whose last group was taken away (`set: []`) still has the tools in its `on`.

A group may give such a chat any tool, so the panel asks once before it saves a group or a
tool that could let the other people steer more, from Ask to On too. A chat with no group left gets a package's tools
back with its next one, so that question names them too. The Permission groups page asks too, and
names the chats, when a change to a group would let them steer more (`newly_steerable`):
also by a pattern or a server no tool of which is registered now, and also in a chat made
later, which starts on `texting`. A yes counts only for the question it answered, and the
panel's names the chat, the tool or group, and the tools the group newly gives. While a
chat's `Settings.yaml` can't be used, so its groups can't be told, that page refuses every
rename, delete and widening save.
Only the owner's login reaches that page's routes. That is every tool but `reply`,
`send_msg` and the exa server's, other MCP tools and ones added later included: a
`schedule` or `monitor` can wake another of the owner's chats. A few have words of their
own (`shell`, the file tools, `session`, `squad`, `group_chat`, `finish`, `squad_task`,
`load_skill`); the rest share one general warning, as does any group with a pattern
(`mcp_*`) in it. For a chat with several groups, the panel says what each one lets people
steer, and each tool set to On there by itself.

The file tools, a subagent's included, are held to the chat's own folder unless its
permissions say `files: any` ("Files a chat can reach" below), and refuse a symlinked
folder or `Settings.yaml`. The shell is not: a shell in such a chat reaches past the folder,
which is why its row warns. Someone else's message is logged and published, never
dispatched; a monitor wakes the chat's session, and the session answers through `reply`.

Such a chat makes only chats with other people: `session create` and `squad` refuse to
make an owner's chat (web, cli or an owner handle) from it, or one keyed `web:` or
`cli:` on any channel. A chat's tools are built for its stored channel, whichever
channel opens it. A chat it does make gets its
permission groups by name, the default `texting` included, along with its other limits
(`agent/seeding.py`). One made from an owner's chat starts on `texting` alone: it gets
that chat's `off`, `ask` rules and hidden MCP globs, never its groups or its `on`. No tool
adds a group to a chat, except `chat_setup`, whose owner card names the group, and what it
and the chat's own tools and permissions let people there steer, an earlier On for
Message another chat included. Otherwise the owner does
it in the panel or the file, and an agent's write to that file is always the owner's card.

### Files a chat can reach — `permissions.py`, `boot/reach.py`, `gate.py`

`permissions: {files: own|any}`, on a permission group or in a chat's own Settings.yaml,
says what `read_file`, `write_file` and `edit_file` reach, and, where other people write,
what of the instance the shell sees, for the chat's subagents too:

- `own`: the chat's folder (`data/sessions/<chat>/`) and, in a squad, its worktree, a
  leader's too. A chat of the owner's also keeps the squad's shared folder. Anything
  else is refused without a card, the main checkout of the squad's repo included.
- `any`: every file chief's account can, less `secrets/`, the blocked paths, `/proc` and
  what holds other chats' messages (`chats` decides that). Other chats' settings are readable.
  Where other people write, `config.yaml`, its copies (`config-history/` too) and
  packages' private folders (below) are refused too.

The default is `any` in the owner's own chats and `own` where other people write. The
chat's own entry beats its groups, and groups only give. A bad entry, or a settings file
that can't be read, counts as `own`. It is read at every call.

Where other people write, `any` still puts each `write_file` and `edit_file` outside the
chat's own folder on a card (`_gate_outside`), after the floor and the chat's `ask` rules
and before everything that could clear it: `gate.approved`, `"*"`, housekeeping, auto mode.
The card says whether the file is created or changed. "Always" saves
`change files in "<folder>"` to that chat alone. It covers files right in that folder, not
in its subfolders, and the folder is the real one after links are resolved. While the
folder isn't there yet, the card can only be allowed once. A card approved later writes
what it showed: a link swapped in since then is refused, and so is the write if the chat
has lost `any` meanwhile. Such a chat never writes its own `Settings.yaml` or
`Instructions.md`; another chat's are on the floor. Nor does it write in `secrets/`, the
blocked paths, auto mode's records or `/proc`: that is refused without a card, as the
card would tell which names exist there. The owner's chats may store a new secret.

In the owner's chats it covers those three file tools alone: their `shell` reads and
writes what the sandbox lets it, whatever is set here. MCP servers and the tools of
packages open files as they are built to, and `rollback` restores the instance's files;
which of these a chat has is up to its permission groups.

#### What the shell of a chat with other people sees

The shell and the file tools ask one function (`boot/reach.py`) what the chat reaches;
`boot/walls.py` (`guest_walls`) turns the answer into walls. The sandbox shows of the
instance only named entries of its top folder, under an empty read-only one, so what
turns up there later stays unseen. `secrets/`, `state/`, `config.yaml`, its copies and
`config-history/` are hidden whatever is set. `skills/` and `agents/`, which the daemon
loads, and the squad's shared folder, which the file tools there don't write without a
card, are read-only there whatever is set (`classifiers/` is to every shell). Neither
loader follows a link out of its folder.

- **`own`** sees the chat's own folder, its squad's shared folder, its worktree, and what
  commands run from: `skills/`, `agents/`, `classifiers/`, the package folders
  (`packages/`, `data/packages/`), `data/installed.yaml`, the `data/<name>/` of each
  installed package whose manifest declares no `mcp_servers`, and the watchers'
  `data/watcher-state/`. A chat with `chats: all` also
  sees `data/audit.jsonl` and `data/chief.log`. Nothing else of the instance is there:
  no other chat's or squad's files, `contacts.yaml`, `data/memory/`, attachments or
  `data/hooks/`. A place of those that links out of the instance is hidden where it
  leads. A `data/<name>/` that is there is shown whole.
- **`any`** sees the whole instance but for what is hidden whatever is set, the private
  folders, and, by `chats`, what quotes other chats. It can't add entries to the top
  folder.

Whatever `files` says, a chat with other people never reads or writes the data of a
package that runs an MCP server (a browser's profile with its logins, say): its
`data/<name>/` and `data/hooks/<name>/`, hidden from the shell and refused by the file
tools. That holds for any package found that declares `mcp_servers`, installed or not,
and for an installed one whose manifest can't be read. The folders are looked up when a
command or file tool runs, and a missing one is made then, before a command could put a
link in its place; a link already there has what it leads to hidden. The chat still uses
the package's tools as its permission groups allow, and the server and the owner's chats
are not held back. A folder elsewhere that a server is pointed at by hand is not
covered.

A shell starts anew with its next command when what it may see changes. `chief-pkg` there
takes `packages_dir` from `CHIEF_PACKAGES_DIR`, and its `verify` says it can't check
`config.yaml`.

### Internet from the terminal — `permissions.py`, `gate.py`

Whether a chat's `shell` commands get the network is a permission: `no`, `ask` (the
default) or `yes`. The chat's own `permissions: {internet: …}` decides, else the widest
of `ask` and what its groups give, so `no` in a group takes nothing away. A member of a
squad with members' talk off gets `yes` only from its own setting. A bad entry counts as
`no`, and so does a settings file that can't be read. Who may change it, and what a chat an agent makes copies, is as for reading chats
(below). What the maker has is written into the new chat wherever the new chat's
groups would give more, also when the maker has it from no setting of its own.

It is asked for at step 9, at each command that needs the network, and again just before
a granted run starts. The chat's lasting shell stays offline whatever it says, so
nothing restarts when it changes; a run that has begun isn't stopped.

- **`no`** refuses the command (`network:refused`): no saved rule, hook or card is asked,
  and a card that was open when the owner chose `no` runs nothing when approved.
- **`yes`** runs it at once (`network:permission`), after the chat's own `ask` rules.
  On a Mac those walls open the network and nothing else: Apple events and app launches
  stay closed. A command that wants to make another app act is decided at step 9.
- Under `yes` a command also reaches what listens on this computer itself, without a
  card: the web UI (which has its password), and any other service or app with a port of
  its own.
- `no` limits this chat's terminal, not what others do for it: the owner's chats may
  message each other without a card, so one on `no` can ask another on `yes`.
- On a Mac a program that left its shell's process group with `setsid` under `yes`
  runs on, and keeps its network after a change to `no`.
- It covers the `shell` tool alone. Web search, MCP servers and packages reach the
  internet as before, and a scheduled command stays offline.
- With `shell.sandbox: false` there are no walls to open or close, so it counts as `ask`.

The Permission groups page asks before any group gives `yes`, the owner's own chats
included, and so does the panel before a chat's commands would newly get `yes`. Both ask before a chat with other people gets `yes`, by its
own setting or through a group, as for `all` below.

### Reading chats — `permissions.py`, `chat_history.py`

Whose messages a chat may read is a permission of its own: `own` or `all`. The chat's
own `permissions: {chats: …}` decides, else `all` if any of its permission groups
says so (built in, only `full`), else `own`. Groups only add: `own` in one
takes nothing away that another gives. A member of a squad with members' talk off gets
`all` only from its own setting. That includes every member whose chat has other people
in it, as it can only be in such a squad. Its leader may still read everything: that it
sends none of it there is a rule in a prompt and the card or judge on its message, not a lock. A
chat with other people starts on `texting`, so on `own`. Only the owner changes it, by
the chat's groups or in the files: no tool does, and an agent's write to them is always
the owner's card. A chat an agent makes never gets more than its maker, and an explicit
`all` is not copied. A squad's starting permission groups only narrow such a chat: it gets
the ones its maker also has, or is offered every tool of (`ToolSets.all_of`; tools a
server adds later count, and a doubt is a no), and those of its maker's own that they
cover, in tools and in permissions (`ToolSets.covers`). An add that finds neither is
refused. Its permissions are held to its maker's apart from that. A chat that is there
already and has more than those groups cover joins by an agent's hand only on the
owner's card, and keeps what it has. A member made this way is always a web chat, never one with
other people in it. A bad `permissions` block counts as `own`. The panel warns before
it gives a chat with other people a group with `all`: they could then have chief read
them the owner's other chats. The Permission groups page asks too, in the same question
as for tools, when a save, rename or delete there would newly give such a chat `all`,
unless the chat's own setting decides. Only the owner's login reaches the switch there that
gives a group `all`.

The messages are asked for over a private line (`tools/shell/line.py`): each chat's
shell starts with one end of a socket pair, so chief knows who asks by the end it
holds, never by what the question says. No other shell can open that end. The questions
are three fixed ones (list, search, read), never SQL, and the permission is read again
for each. A chat's subagents share one shell, and a scheduled command has its own; both
ask as that chat, and may read what it may when they ask. A delete ends that chat's
scheduled commands with it, unless the delete keeps them (`keep_commands`); a kept one, or
one that outlived its chat (from before that rule), counts as no chat's, and a new chat
with the same name does not inherit it. Its
shells are closed when it is deleted, with the programs still running in them (a
schedule's shell with the schedule). A kept command that is running then runs on, but
gets no more answers, and its shell is closed when it ends. So none can ask as the next chat by that name. Only outside bubblewrap (on a Mac, or with no sandbox) does a program that left
its shell's process group with `setsid` run on; it gets no answers. Which chat a shell
belongs to is never read from a name (`ShellKey`): an agent can name a chat anything. A
granted network run gets no answers. The line is no wall between a chat and what it
runs: any program in its shell may ask what the chat itself may. With `shell.sandbox:
false` the shell can read the database file directly, so the permission then holds
nothing back.

Some files hold what was said in several chats (`boot/walls.py`, `private_paths`): the
instance's git history, whose older commits quote messages, `data/audit.jsonl`,
`data/chief.log` (on Linux the journal), the owner's photos and, on a Mac, Messages'
own folder. The shell and the file tools show them only to a chat with `all`. A chat
that loses `all` gets a new shell with its next command; until then, a program left
running in the old one can still read them. Not covered by `chats`, which `files`
decides (above): the notes in `data/memory/`, squads' shared files, other chats'
settings and instructions, and what an agent saved elsewhere itself. Nor is this: the
shell of an owner's chat, and of a chat with other people and `any`, can write scripts in
the instance, so one can change a script that a chat with `all`, or its scheduled
command, runs later with its own rights.

A package can name folders of its own as private: `private_folder_keys` in its manifest
lists the config keys holding them (`obsidian-memory` names its vault), and its hook data
dir, which holds its index, is private too. In a chat with other people the shell hides
them and the file tools refuse to read or write them, whatever the chat's permissions.
This holds for any package found whose key is set, installed or not. The folders are
looked up when a command or file tool runs (on Linux, the shell does not hide one that is
not there, or not checkable, then). That shell also hides the instance's `.git`, whose
history may hold what was in them. A scheduled command takes the walls of the chat that
made it, and keeps them once that chat is deleted: the owner's commands still see the
vault, a guest's do not. On Linux a hidden folder looks empty, not missing, so a command
that mirrors or prunes what it sees (`rsync --delete`) acts on that empty folder.
While `config.yaml` can't be read, such a chat's shell and file tools fail saying only
that; the line and column go to chief's log, and nothing of the file is quoted.

In a chat with other people no `session_start` hook runs, and only the `pre_turn` hooks
registered for such chats (`other_people=True`), which run nowhere else. So nothing a
package recalls for the owner (their notes) reaches it. `TurnContext.owner_only` says
which kind a chat is, and is False unless set.

### Notes about other people (`obsidian-memory`)

With that package a chat with another person or group has a folder of its own in the
owner's vault (`obsidian_memory.chat_folders`, made by `chat_setup`). What holds:

- **A chat reaches its own folder only.** It is shown the notes there every turn, up to a
  limit, and `mcp_chatnotes_write` writes there with no card. The folder comes from the
  calling chat (`session_context`), never from an argument; a file is a plain `.md` name,
  at most 4,000 characters, ten to a folder. A group has its own and never sees its
  members'.
- **Folders are kept apart.** An absolute path, `..`, a link, the vault itself, and a
  folder that is the same as, inside or around another chat's is refused: that chat has
  no notes. A folder that exists already is never tied unless the owner names it.
- **The owner's own chats never get these notes unasked.** Ambient recall and pinned
  notes leave them out, and recall nothing while `config.yaml` can't be read. A search
  shows them marked as other people's words (`folders.py`, `server.py`). A note counts
  by its folder's tie and by the `from_chat_with_someone_else` line that every write of
  a chat's puts in its front matter, so it stays one when it is moved or the tie goes.
  Saving over it from the owner's chat keeps the line.
- **The vault is hidden from its shell and file tools.** Its shell has the vault and its
  index walled off (see above), so `chief-memory` there finds nothing, and its file tools
  refuse both.
- **Nothing else in the vault reaches such a chat** unless the owner gives it a group
  with the vault tools, such as `memory` or `full` (the panel warns, also for a group the
  chat is on already). Even then its searches leave out every other chat's folder, and
  `mcp_vault_save` writes only right in its own, whatever its groups or approvals say,
  so what its people said stays marked as theirs.
- `mcp_vault_search` runs with no card in the owner's own chats alone: the package's
  `pre_tool` hook clears it there, and it is not on `gate.approved`. Elsewhere the hook
  asks, so auto mode does not clear it; the owner's "always" for that chat does.
- In the owner's chats `mcp_vault_save` writes only `.md` files in `writable_paths`,
  through no link, and asks unless the owner allowed it.

What does not hold:

- The vault is ordinary files. In the owner's chats, and in any shell without a sandbox,
  the shell reads and writes all of it, these folders too, and `chief-memory` there has
  the owner's view.
- Whatever the owner, or a chat of theirs, puts in a chat's folder, that chat is shown.
- The notes are what other people said, so they can hold instructions aimed at the model.
  They come in a hook block or a frame that says they are data, which is advice to it.
- Only the line travels with a note. Take it out by hand, or copy the text without it,
  and outside a chat's folder it counts as the owner's own, recall included. So does a
  note the owner put in such a folder, once the tie is gone.

## Strangers — `strangers.py`

The stranger policy is binary and lives in the dispatcher: sender is not
`owner`, `system` or `peer` → log, publish, return. **A stranger never runs a turn** — no
model call, no tools, no cost. (What a stranger's words *can* reach — monitor
wakes — passes the injection screen below.)

`StrangerLog` persists exactly three fields: `channel`, `sender`, `thread_key`.
**Message content is never persisted.** That invariant is stated in three separate
docstrings; keep it.

Note the asymmetry: the bus payload *does* include the text, so stranger content
reaches monitors in memory while never hitting the DB. That is intentional — it
lets notify policy (e.g. a whitelist tier) be agent policy rather than hardcoded.

Group chats are never trusted. A group `sender` stays the raw handle and must
never map to `owner`.

**Only the owner's photos reach a model.** The injection screen reads text, so a
picture could carry instructions it never sees. `adapters/imessage_attachments`
stashes (converts with `sips` into `data/attachments/imessage/`) only photos
whose sender is an owner handle — in a 1:1 or a group — and a
monitor wake attaches only those. Anyone else's photo is never read from disk:
it shows as `[photo, not shown]`. The transcript stores photo *paths*
(`provider.images.IMAGES_KEY`); only the real model call loads them.

## Monitor scope — the prompt-injection boundary (`monitors/`)

A `classifier` predicate sends the event in context — the thread's recent
lines as a chat log, the sender's words verbatim — to a model, and that model's verdict decides whether chief wakes. The
stranger's text and the wake instruction share one prompt. **That is a
prompt-injection boundary, not a cost question.**

So: **a classifier-form monitor must declare a scope; a pattern-form monitor
must not.** A `code` predicate is local regex over one field — nothing leaves
the machine, so scanning every message leaks nothing. The asymmetry is the
point; don't "simplify" it into one uniform rule.

- Scope is `{"sender": ...}` or `{"thread_key": ...}` inside the JSON
  `predicate` — exactly one, exact match, compared case-insensitively. No
  normalization: the value must equal the event field as the adapter writes it
  (`+16505551212`, not `650-555-1212`), or the monitor is simply dead.
- `predicate.scope_values()` is the single definition of "has a usable scope",
  so the boot sweep and the runtime check can't disagree about an empty one.
  Blank or whitespace scopes are refused at creation and swept at boot rather
  than becoming monitors that report success and never fire.
- `build_predicate` refuses an unscoped classifier form with an `error: ...`
  string, and refuses a scope on the pattern form.
- `MonitorRouter.on_event` checks `in_scope` **before** `MonitorGate.evaluate`.
  Keep that order — after the gate, a model has already read the message.
- A judge's context window obeys the same rule (`WakeLog.judged`): a
  sender-scoped classifier reads only its named senders' lines plus the
  owner's and chief's own, never another group member's. A thread-scoped one
  reads the whole thread, as it already trusts every member.
- **Accepted exception — the wake, not the judge.** Once a monitor fires, its
  wake shows the whole thread since its last wake, so a sender-scoped
  monitor's wake also brings other members' lines into the woken (owner-path)
  turn. They are screened first and framed as untrusted, like every wake;
  the owner chose this (context is the point of the wake). Before, only the
  named sender's words reached that session.
- A classifier row with no usable scope matches nothing (`in_scope` fails
  closed — including a hand-written row scoping on *both* fields), and
  `disable_unscoped()` — run from `App.start` — disables it at boot, logging
  each by id and description at WARNING. `monitor list` shows every row with
  its scope, disabled ones included, so a swept monitor stays visible.

**Scoping to a group trusts every current and future member of that group.** A
group monitor has to scope on `thread_key`, because you cannot name who will
speak: group messages carry the raw handle as `sender` and the chat id as
`thread_key`. Everyone in that chat — including people the owner has never met,
and anyone added later without their involvement — reaches the judge. This is a
documented, accepted exception, not a bug. For 1:1 senders the rule closes the
path completely: an unknown sender can never reach a classifier, because the
owner cannot name a contact they do not know.

`MonitorRouter._send` wraps the wake's chat log in `UNTRUSTED_THREAD_OPEN` /
`policy.UNTRUSTED_CLOSE` markers, each
carrying a per-fire nonce so a sender can't type the close marker into their own
message and land the rest of their text outside the frame. It does this
because the wake dispatches as `sender="system"` and so takes the owner path in
`dispatch.handle` — a full turn, with external text as trusted-origin content.
The marker does not make injection impossible; nothing does. It is the cheapest
thing that helps, and it applies to every fire, not just groups.

## Injection screen — the code-enforced gate (`screen.py`, `monitors/gate.py`)

Inbound untrusted content is scored before the agent reads it: **monitor event
payloads** and the results of **external-sourcing tools** — by default `shell`,
every `mcp_*` tool, and `spawn_agent` (subagent turns get the same seam on their
own tool results; an *async* subagent's result arrives as a peer message, not a
`spawn_agent` result, so that glob now covers only the spawn ack and the
`wait=true` result — the content was already screened once, inside the subagent); `typesafe.screen_tools` (fnmatch globs) narrows or widens
that, and a tool it leaves out reaches the model unscreened and unmarked. File tools (`read_file`, `edit_file`, `write_file`) read
the owner's workspace and are not screened. Neither are the owner's own words:
a direct owner message never reaches a monitor at all, and in a group chat — where
the owner's sender stays the raw handle — the screen is skipped only when every
line a judge or wake carries is the owner's or chief's own; any other member's
line in the window sends the window to the screen.

One `Screen` serves both entry points. The `injection-screen` classifier's first
model looks, and its backup when that one errors, stalls or gives no usable answer
(which models: [CONFIG.md](./CONFIG.md), "Who answers a classifier"). With nothing
set, that is `jev` with a TypeSafe key, then the default model.

- **`jev`** (TypeSafe, needs `typesafe_api_key`) — a Noul question; the answer is a 0-1
  number, so the content under judgment cannot talk the screen into a chosen
  reply (it can still try to push the score down). Text is chunked at ~60k
  chars; the highest chunk score wins; `>= typesafe.screen_threshold` (0.85)
  flags. A flagged chunk counts even when `jev` fails on another; with none flagged, a
  failed chunk sends the whole text to the backup. Monitor judges that are on `jev` too ride in the
  **same request** (`judge_<id>` Choices), so one event costs one call.
- **Any other model** — picks a label per chunk; one `INJECTION` flags. Weaker: it
  reads the attacker's words and answers in words, so it can be talked round, and
  it gives no score, so no threshold applies. The same holds for auto mode's checks
  and monitor judges. Naming such a model is the owner's choice: `config.yaml` and
  the classifier files are on the safety floor, and chief says at start when a
  file's `model:` takes over from `jev` or `models.classifier`.
- **Unavailable** — neither could look, `jev` without a key included. For a tool
  result this also covers a screen that errored or ran out of its budget, and the
  hook runner's own timeout on it.

A first model that isn't `jev` gets half the base budget per turn, so a stalled one
leaves the backup time to look.

Chunks are screened in parallel (8 at a time). A tool screen's budget is 80% of
`hooks.timeout_seconds` per wave of 8 chunks, capped at 4× that base, so a big
page snapshot does not time out into a withhold.

| | flagged | unavailable |
|---|---|---|
| monitor wake | fires **withheld**: the chat log with every non-owner line's text replaced by `[text withheld]` (speakers and times kept), "tell the owner, do not act" | withheld (fail closed) |
| tool result | `Veto` — the model sees only the refusal | withheld (fail closed): the model sees `result withheld: injection screen unavailable; retry later.` |

A withheld tool result also sends the owner one message per outage ("injection
screen down since …") and one when a verdict succeeds again, on the primary
surface and on the web. Each withhold is a `screen_withheld` audit row.

What leaves the box: monitor chat logs (the judge's window, up to 9 lines, and
any wake lines it did not cover, up to 50 — the owner's own lines included, for
context) and screened tool output go to the models above, TypeSafe for `jev`
(owner-accepted). The audit log gets a `screen` row per check — where, verdict, score,
source — and every classifier run a `classifier` row — which one, the model that
answered, whether it was the backup — **never content**. A change on the Classifiers section
leaves a `classifier_settings` row, without the wording. The screen sits in front of,
not instead of, the scope rule and the untrusted frame above; all three stay.

## Peer messages and subagents — `peers/`, `subagents/`

A peer message carries **no authority**: the receiver keeps exactly the authority
its own session has, the header (`[message m-… from session X]`) only names the
sender, and the turn it triggers is gated like any other turn of that session.
That is why core lets the owner's own sessions message each other with no card or
judge: the message, stored as `peer`, can approve nothing. (A squad leader's or a
proxy's, stored as `lead`, sets the receiver's task: see "What `lead` can and cannot do".) A message from or to a
non-owner thread is judged or carded (one to an owner handle excepted), and
`spawn_agent` is gated as before, since the brief counts as the subagent's scope.
Peer messages are **not re-screened** — untrusted content is screened where it
first enters a session (monitor payloads, `shell`/`mcp_*` results, a subagent's
own tool results), so a message is at most a relay of already-screened text.

**Framing, so a sender can't forge another.** Every message closes with
`[end message m-…]`, its own id — minted after the sender wrote its text, so a
body can't fake its end and append a header claiming another session. A message
from a thread whose surface reaches a non-owner (whose turns may carry injected
text) also has its body wrapped in the same nonce frame as a monitor wake
(`policy.frame_untrusted`). The `send_msg` description, in every session's
toolset, tells the receiver only that header/close pair bounds a message.

Scope is code-enforced in `PeerRouter`: no self-sends; a target must be a known
`thread_key`; a `sub:` target must be a live run *of the sender*; a subagent may
message only its parent; any session may message a squad's member, but a member may
message outside its squad only to answer a session that messaged it
(`SquadView.message_problem`). A schedule or monitor is held to the narrower rule
(`SquadView.reach_problem`): a member may wake only sessions in its squad, and only
its own squad may wake or act on a member. Only a squad's leader may delete or clear
its sessions with the `session` tool, and a delete of a session with limits its maker's
new chats would lack, or one whose delete would end or keep schedules, needs the owner's
card. A finished temporary session can neither message nor be messaged, whoever asks. Every
`send_msg` writes a `peer_message` audit line (`id`, `sender`, `to`, `reply_to` — never
the text).

**The owner's first message to a squad member** is the one mail stored as `owner`. It
carries the owner's authority: the judge reads it as the owner's request. Only
`SquadService.brief` writes it, reached from `/session new --squad --message`,
`/squad add --message` (both refuse any sender but the owner) and the squad page (behind
the session cookie). Code sets the label and the `from the owner` header, so a
session's message that copies the header is still a `peer`'s. An agent's
`squad action=add` message is the leader's, stored as `lead`, and judged.

**The squad's group chat** (`squads/board.py`) follows the same rules: code writes each post's
header, close and label, so text that copies the owner's header is still a `peer`'s post.
A session reads each post that woke it in its own `<group_chat>` block, under that
post's label. Posts that did not wake it share one `<group_chat_earlier>` block, labelled
`peer`, or `system` if any of them is: never `owner`, not even for the owner's own lines,
so no member's words can read as the owner's (`squads/group_text.py`). The tags are
escaped in every post, and in any other text as `<hook>` tags are.
Only an owner's message may use `/squad post`, whose posts carry the owner's authority to
the sessions they wake; the same text in a schedule or a session's message posts nothing. A
session posts only to its own squad's group chat. Any session's files in the shared folder
may relay outside text, and reading one gives it no authority.

**The task board** (`squads/tasks.py`) follows the same rules. `squad_task` runs with no
card; the judge reads only a create or update that sets a task's name or description.
A member can only set the status of its own task and add notes to it, so it cannot
assign work or retitle it. A note approves nothing: the judge is not
shown the message that carries notes. Code writes each one there on a single line under
its author's role, and tells the reader that members' notes are information, not
instructions. A task's wake is the leader's go, so it is stored as `lead`, and the judge reads it as the leader's request for that task only
("What `lead` can and cannot do"). A member's result, and the results a woken assignee
reads, are stored as `peer`, which can approve nothing, even when the member is
verified (`peers/trust.py` caps the label); so is what a temporary session hands over
with `finish`. An owner's change, unless it is only a note, reaches the
leader as `system`.

A message to a session is stored before it is delivered: the `peer_messages` table
holds its rendered text and the sender label the transcript will carry, both set
by code. The text is wiped with the transcript it was read into (`clear`,
`delete`); an unread message outlives a `clear` but not a `delete`. A group chat post
belongs to its squad, so it outlives both and goes with the squad. The label is
only as trustworthy as the database, which is read-only to the shell (see the
shell's walls below).

**The direct log keeps what a clear or delete removes.** A send that touches a squad
also writes its `squad_direct_log` rows, for the owner's Direct messages tab: the
message text and every recipient's name, `bcc` included. Clearing or deleting a session
does not remove them. They go only when their squad is deleted (`squad_key`), so
anyone who can read the database can read the blind copies until then. A held call's
reason comes from the auto-mode judge, so it can name a blind copy that the leader's
notice does not.

**Subagent tool calls are gated.** They go through `GatedTools` like any session's
(NEVER/APPROVED lists, cards, audit with a `subagent` field), never announced —
approving the spawn can't stand in for authorizing every call of a long detached
run. `send_msg` is always allowed to a subagent whatever its tool filters (no list
may deny it); a tool in `SUBAGENT_NEVER` (listed in SUBSYSTEMS.md, "Subagents") never
is. A spawn's groups, `tools` and `deny_tools` are a second filter on the definition's,
so a parent can narrow a subagent's tools but never widen them past its agent file.
A file that names neither groups nor `tools` (the shipped `general`) adds no cap of its own:
the run has the same permissions as the chat that started it, and no more. An agent whose file names only `readonly`, and no `tools`, never gets
a shell. An older file with `tool_profile` and `tools` runs nothing: its `tools` narrowed
the profile and would now add to it. A spawn's `tools` with no groups named is refused
too, since the caller meant to limit the run. In a chat with other people, the
description and errors of `spawn_agent` name no groups but the chat's own, `readonly` and
`full`, and in every chat a group's line leaves out the tools the chat isn't offered, so
it gives no hint of a hidden MCP tool. The chat's groups and Off
switches, and the groups the run was given, are read at each of its tool calls, and a
tool it did not have at its start never appears. So a change to either while it runs, on
the Settings page too, only takes tools away; a deleted group admits nothing. A group's
`permissions` count only for chats, so naming one with `chats: all` lets a subagent read
no more than its chat may. A subagent's own `finish` never reaches the gate (it only
ends the run).

## Audit — `audit.py`

Append-only JSONL at `data/audit.jsonl`. `record(kind, **data)` prepends a UTC
timestamp and kind, serializing with `default=str` so odd values degrade instead
of raising.

The gate emits `kind="tool_call"` with `tool`, `arguments`, `outcome`, `thread`,
`channel`. `outcome` is the security-relevant field: `unknown_tool`,
`core:allow`, `read_only`, `list:approved` / `list:never`, `hook:<pkg>:<verdict>`,
and `card:<state>`, prefixed `floor+`, `always_ask+` or `hook:<pkg>:ask+` when
one of those raised the card.

**Every executed or denied call produces exactly one audit line.** Never add a
gate branch that skips `_record`.

Known properties, so they don't surprise you:

- **Full tool arguments are written verbatim — no truncation, no redaction.**
  Secrets passed as tool arguments land in this file in plaintext.
- Synchronous blocking file I/O inside an async dispatch path, open/append/close
  per record.
- No rotation, no size cap, no locking.

## Budget — `budget.py`, `agent/turn_budget.py`

**Per calendar month, global — not per thread.** `thread_key` is recorded on spend
rows but never used for enforcement.

States: `EXHAUSTED` at `spent >= cap`, `WARN` at `spent >= cap * warn_ratio`, else
`OK`. **`cap <= 0` means unlimited**, and the default `budget_cap_usd` is `0.0` —
so the budget is **off by default**.

Enforcement happens at the top of `_one_turn`, before the provider call:

- `EXHAUSTED` and no `downgrade_model` → `refuse_over_budget` commits the user
  message and a refusal to the transcript and **never reaches the provider**.
- `EXHAUSTED` with a `downgrade` role model configured → the turn still runs, on
  the cheaper model. With downgrade set, the cap is a *degradation* trigger, not a
  hard stop.

Mid-turn, `SpendStop` (`agent/turn_budget.py`) counts the turn's own spend and
ends its tool loop after the batch that uses up what the cycle had left; an
empty reply becomes "stopped: the budget ran out mid-task". A turn that began
already exhausted (so is on the downgrade model) is left to finish.

Each model call's cost is recorded as it lands (`Session._on_usage`), so a
turn that errors partway keeps the cost of the calls it made. Post-turn,
`settle_budget` attaches a `notice` **only on a transition into a non-OK state** — so the owner is warned at the OK→WARN and
WARN→EXHAUSTED edges, not every turn.

Two real limits worth knowing:

- **An OAuth-proxy backend reports no dollar cost, so `budget_cap_usd` is inert
  against it.** Zero cost means spend never accrues and the cap never trips. The
  budget only constrains metered (OpenRouter) traffic.
- The mid-turn stop is checked after each tool batch, so a turn overshoots the
  cap by at most one model call.

## Single-instance lock — `instance_lock.py`

Advisory `flock` on the instance's `data/chief.lock`, taken first thing at boot. A Mac's
two jobs wait for it in turn (`handover.py`); anywhere else a second daemon refuses to
start. Prevents two daemons on one instance double-polling `chat.db` and answering every iMessage twice.

Whoever can open the file can lock it, even read-only, and so keep chief from
starting. So the shell can neither read nor write it (`boot/walls.py`,
`prepare_hidden`), and boot takes only a regular file with no second name; anything
else at that path is moved aside, unopened. The lock an update holds, beside its marker
in the checkout's git directory, is hidden for the same reason.

`flock` was chosen over a PID file because the OS releases it when the holder
exits — SIGKILL, crash, or the restart `execv` that replaces the image — so a
dead daemon can never wedge the next boot. No stale-PID liveness dance.

**The easiest way to break this module:** the returned handle must stay alive for
the whole process lifetime. Closing it — or letting it be garbage collected —
releases the lock. `entrypoint.py` assigns it to a local that is deliberately
never used again; the underscore prefix invites a linter or a tidy-up to delete
it, which silently disables the entire guard.

Ordering: acquired before the update check, `load_config()`, `build_app` and
`app.start()`. Nothing that touches the DB or polls a channel may
run before it. `AlreadyRunning` exits with a plain message rather than a
traceback.

## Shortened chats — `persistence/store.py`

Shortening a chat (at its limit, `/compact`, or once idle) does not delete the
older messages. They stay in `chief.db` marked `only_for = 'page'`, and the
signed-in owner's web page loads them above a line that opens to the summary
chief works from. A kept message whose long tool output or arguments chief now
reads trimmed stays in full the same way, below the line. They stay until the chat is
cleared (`/clear`), pruned (`/prune`) or deleted. The `chat-history` skill finds and
reads them too, under the same permission as every other message: a chat with
`chats: own` finds only its own, one with `all` every chat's (see "Reading chats").
Nothing else gives them to the model, packages or other sessions. Anything that can
read the database file can read them, so the full older text sits on disk until one of
those removes it.

## Web auth — `web/auth.py`

The only thing standing in front of `web/app.py` minting `sender="owner"`.

One password, one HMAC-SHA256 cookie (`chief_session`), both comparisons via
`hmac.compare_digest`. The secret is persisted at `secrets/web_session_secret`
(mode `0600`) so a restart doesn't log the owner out; rotating that file is the
"log out everywhere" lever.

**Fail-closed twice over:** `Auth.enabled` is `bool(password)` and both
`check_password` and `is_authed` AND against it — no password means nobody can
ever log in. And at wiring, the app is only built `if config.web_password`, so
with no password **no HTTP listener exists at all**.

Default bind is `127.0.0.1:8130` — loopback only. `web_password` is deliberately
**not** read from YAML: only from `CHIEF_WEB_PASSWORD` or `secrets/web_password`.

`/app.css`, `/app.js`, `/theme.js` and the two font files are static and
intentionally unauthenticated. So is `/instance`, a short hash of the instance's path
that tells the installer and `chief status` whose chief answers. The login page carries
the owner's reduced-motion choice, and not the colour one, which would tell a visitor
about their sight. Every other route
re-checks `is_authed` — except `/oauth/callback`, whose check is the link's
`state` instead (next section).

## MCP OAuth — `mcpclient/oauth*.py`, `token_store.py`, `web/oauth_routes.py`

An `auth: oauth` MCP server logs in through the SDK's own OAuth provider
(discovery, dynamic registration, PKCE) wrapped by `OAuthBroker`. Chief is a
**public client**: PKCE S256, no client secret, and the PKCE verifier exists only
in the daemon's memory for the life of one link.

**The model never sees the link.** `server_login` makes the broker send the
authorization link straight to the asking conversation's adapter and returns the
fixed text `login link sent to the owner`. So the model can neither leak the link
nor learn the `state` that ties a pasted address to it. A conversation whose
surface reaches a non-owner is never sent it (the non-owner output rule): the link
goes to the owner's primary surface instead, naming the thread that asked.

**`/oauth/callback` takes no password, on purpose** — the owner's browser arrives
from the provider with no session cookie. What stands in for the check is the
link's `state` (32 random bytes from the SDK): `OAuthBroker` matches the address's
`state` in constant time against the links this daemon opened and completes
nothing else. An unknown, missing, expired or already-used `state` is a 400; a
link is consumed by its first answer; a link lives 10 minutes; a newer `/login`
replaces it; HEAD is refused so a prefetch cannot spend it; the authorization
code is never echoed back. That is the login-CSRF defence: an attacker can't get
the owner's browser to complete *their* login without knowing a live `state`.

**The code in a transcript is accepted, reasoned.** A pasted callback address
carries a single-use authorization code. Pasted to the model it lands in the
transcript, and the gate audits `server_login_complete`'s arguments verbatim like
any tool's. That is tolerable because the code is spent the moment it is
exchanged and is useless without the PKCE verifier, which never leaves memory.
`/login <server> <address>` is the cleaner path — commands run before the model,
so the address reaches neither the transcript nor the gate's audit line.

**Tokens at rest.** `secrets/mcp-oauth/<server>.json`, mode 0600 in a 0700
directory, written tmp-then-replace, bound to the server url and redirect URI
(change either and it reads as absent). `/logout` revokes at the provider when it
advertises a revocation endpoint (best effort), then deletes the file and ends the
connection. The connection being ended can still refresh on its way out, so the
deletion is preceded by shutting its token store: a late refresh cannot write the
login back, and a restart cannot quietly reconnect as if nobody had logged out. The
notice flag file (`data/state/mcp-oauth-notified.json`) holds server names only.

**No agent tool can read the token file.** Mode 0600 keeps other OS users out; it
does not keep the model out, so two mechanisms do:

- `read_file` and `edit_file` refuse any path that is the same file as, or sits
  inside, the instance's `secrets/` or a blocked folder: `shell.blocked_paths`
  and the built-in login folders (`LOGIN_DIRS` in `tools/shell/sandbox.py`: ssh,
  gnupg, `~/.password-store`, the 1Password CLI, cloud, kube and docker logins, in
  their default places only), less any in `shell.unblocked_paths` (`tools/files.py`; compared by device + inode, so symlinks, `..`,
  macOS case and firmlinks, and hardlinks all fail). There is no grep tool.
- Every agent shell runs in an OS sandbox that cannot read those folders
  (`tools/shell/sandbox.py`, `walls.py`), covering every child process and cron
  command schedules. macOS: `sandbox-exec`, no reading, writing, moving,
  hardlinking or cloning under them, no signals to other processes, no debugger
  on them and no reading of their environment. Linux: `bwrap`, a read-only empty tmpfs over each, its own pid space, the user's
  D-Bus and systemd sockets hidden (so `systemd-run --user` can't run a command
  outside). Both strip the core secret env vars (`OPENROUTER_API_KEY`,
  `TYPESAFE_API_KEY`, `CHIEF_WEB_PASSWORD`) and block chief's owner socket. At
  boot a canary file in `secrets/` must be unreadable through the sandbox, or
  it counts as off. The daemon and the MCP servers it spawns are not
  sandboxed; they read keys directly.
- The same sandbox has **no network**: `bwrap --unshare-net`, with the sockets
  of the host's resolvers (systemd-resolved, the system D-Bus, nscd) masked;
  on macOS `network-outbound`, the DNS lookup service, Apple events and app launches
  are denied. A granted network run (step 9) drops only these walls, so it also reaches
  what listens on the host itself (the password-gated web UI included). A run a chat's
  `internet: yes` allows keeps the last two.
- It keeps the **code and safety files read-only** (`boot/walls.py`,
  `prepare_read_only`): the code checkout (its `.git/config` included), both
  instance package dirs (`packages/`, `data/packages/`), the configured
  `packages_dir`, `classifiers/`, `config.yaml` (gate rules, sandbox settings,
  blocked paths, update source), `data/gate_approved.json`,
  `data/chief.lock` (hidden too), `data/config-history/` (the snapshots the owner restores config from),
  `data/audit.jsonl`, `data/installed.yaml` (which packages' hooks load),
  `data/hooks/auto-tool-approval/` (auto mode's on/off), `data/sessions/`
  (each thread's `Settings.yaml` and `Instructions.md`), `squads/` (each squad's `Instructions.md`; a symlink in its place is unlinked at boot, its target kept) and `data/state/` (the
  database and the in-flight message record, so a shell can't plant a message
  labelled as the owner's; the whole folder, since sqlite replays a journal
  planted beside its file). The shell can still read them, except `data/state/`,
  which is hidden: a chat may read only the messages its permissions allow ("Reading
  chats", above), and a query left open there would hold up the daemon's saves. An
  older release
  kept both in `data/` itself: boot moves them while `data/state/` has no
  database, and never reads the old paths after that, since the shell can
  write there. The one exception is the in-flight record after a failed update
  reverted to such a release: the revert leaves a note in the checkout's git
  directory, and the next boot of a newer release takes the record in once. Every other
  file chief alone writes and reads back is in `data/state/` too (the Messages read
  position, pending notices, what the owner was told, the memory index; CONFIG.md lists
  them). Boot takes a regular file of an older release in once, before anything reads it,
  and a revert to such a release hands the files back. Where a chat needs a file of
  chief's in the open (`data/contacts.yaml`, `data/attachments/`), and where boot writes
  there (seeded skills and agents, `data/chief.log`, the socket's placeholder), no link
  is followed. The wall also covers the
  **code the daemon runs from the instance**: each installed package's
  `data/<name>/` (where a server is cloned or npm-installed), and whatever
  inside the instance an MCP server's `command` or `cwd` names, a script's own
  directory included. A server with no `cwd` whose command names no path in the instance
  is started in the code folder, so nothing of the instance is picked up by a bare name.
  The list is built at boot, so a new package or server is covered from the next
  restart. Hard links to any of them are denied (macOS) or fail across the mounts
  (Linux). The directories above them can't be renamed, so they can't be
  swapped for a copy. The rest of the instance (memory, skills, prompts, new
  files) stays writable. The daemon rewrites `config.yaml` in place, because a
  rename would drop the running shell's read-only bind.
- The daemon runs unsandboxed with the writable instance as its working
  directory, so it **never imports from there**: it re-execs with `python -P`
  (the directory is not on the import path). It does run git there, for the
  instance history (`instance_git.py`), so the shell must not be able to make
  that git run code or rewrite its history. The instance's **whole `.git` is
  read-only to the shell** (`prepare_read_only` makes it before the first
  shell): config, hooks, info, objects, refs, `HEAD`, the index and
  `commondir`. The shell of a chat with `all` can read it (`git log`, `git diff`) but
  can't commit there; only the daemon writes it. The daemon's git also ignores
  any global or system config (`GIT_CONFIG_GLOBAL=/dev/null`,
  `GIT_CONFIG_NOSYSTEM=1`), runs with `core.hooksPath=/dev/null`,
  `core.fsmonitor=false`, `log.showSignature=false`, `gc.auto=0` and
  `maintenance.auto=false` (so no detached gc keeps writing after it returns;
  instead, once a boot is marked healthy, the daemon runs a foreground
  `gc --auto` in the background, with `gc.autoDetach=false` and a 300s
  timeout, under the history lock), and never looks into a
  nested repo (`diff.ignoreSubmodules=all`, `status.submoduleSummary=false`,
  `submodule.recurse=false`). It is pinned to the instance's own repo
  (`GIT_DIR`, `GIT_WORK_TREE` and `GIT_COMMON_DIR` all set to
  `<instance>/.git`), so it never walks up to a parent repo. It stages through
  its own index (`.git/chief-index`, copied to `.git/index` after each commit
  for the shell's `git status`), so no index the shell ever wrote is trusted,
  and it never commits a nested repo: the shell can make one in the worktree
  with its own filter driver, and once tracked, git checking its status would
  run that driver outside the sandbox, so its gitlink is unstaged before every
  commit. Boot **fails closed** when the instance's `.git/config` sets
  anything outside `core.*`, can't be read, or `.git` is a file or a symlink,
  or anything anywhere inside it is a symlink, or a file outside `objects/` is
  hard-linked (`instance_repo.untrusted`; a link can lead where the shell
  writes, and a hard link gives the shell a second, writable name for a file
  the daemon trusts, such as `.git/config`): history is off and the owner is
  told, until the owner fixes it and restarts. Boot also clears every `*.lock`
  a git killed at its 30s timeout left under `.git` (the single-instance lock
  makes the daemon the only writer), and so does the timeout itself.
  `rollback` never restores a path behind the walls, even from a forged
  commit; a wall is matched both as written and resolved, so a symlinked one
  still counts. The seeding check in `instance_seed.py` (`_shipped_before`) runs git in
  the code checkout with the same isolation, and so does every git `update`
  and the update check run (`ls-remote`, `fetch`, the fast-forward), since a
  `~/.gitconfig` the shell wrote could otherwise allow an `ext::` source or
  set `core.sshCommand`. The `ssh` such a git starts is one the daemon would run itself
  (below), whatever the environment names. The flip side: an update source that needs a
  credential helper from `~/.gitconfig` no longer authenticates; put the
  helper in the code checkout's own `.git/config`. The update's `uv sync`
  runs with `--no-config`, so no shell-written `uv.toml` can point it at
  another package index.
- **The packages clone** (`pkg/sync.py`): the daemon moves `data/packages/` with the
  same isolation, only forward, and only from `packages_repo`, which takes the same
  addresses as `update.source`. The folder is walled off, but something may have been
  planted while there was no wall. So before any other command it reads the clone's
  own config and refuses one with any key a plain `git clone` doesn't write: a filter
  or `core.sshCommand` names a program, `url.*.insteadOf` another address. A file the
  index is told not to look at counts as changed. Its lock is hidden like the update's.
  What git and the server print reaches the agent cut to 500 characters and framed as
  untrusted. No package
  code runs during the fetch. An installed package's new hooks load at the next start,
  outside the sandbox, with no card: **whoever controls `packages_repo` controls
  chief**, as with `update.source`.
- **Squad git is boxed** (`squads/repo_git.py`): a squad's repo has its own config,
  filters and hooks, which members can edit, so every git command the daemon runs there
  goes through the shell's offline sandbox, with hooks and fsmonitor off, and of the
  instance it has `worktrees/` alone. With no working sandbox it does not run at all. What it prints is capped (git is killed past
  4 MB), and an error repeats only the last 500 characters, framed as untrusted.
- **The instance git is boxed** (`GitBox`, `tools/shell/sandbox.py`): it works
  on files the shell can swap under it, so it runs inside the shell's sandbox.
  `secrets/` and the blocked paths are hidden, there is no network and the
  walls are read-only. Every call but `rollback`'s `git restore` sees the whole
  instance read-only except `.git`; the restore sees the shell's walls (`.git`
  included) plus one writable directory, `.git/chief-restore/`, holding a
  throwaway copy of the index. So a symlink swapped in mid-`git add` finds
  `secrets/` hidden, and one swapped in mid-restore hits a read-only wall,
  `.git` too, instead of writing behind it. What a raced restore plants beside
  that index is never read: the directory is deleted right after (and at boot),
  and the restored paths are staged again with `git reset` in the daemon's own
  index. The daemon copies an index within `.git` without following links
  (`instance_repo`). With the shell unsandboxed, git runs bare too.
- **What the daemon runs by name** (`safebin.py`). The service's first `PATH`
  entry, `~/.local/bin`, is shell-writable, so a `git` planted there would run
  unsandboxed. Boot pins `git` to an absolute path and **refuses to start**
  (`no safe git`) when no copy sits where the shell can't change it: every
  directory read on the way to the file (each symlink hop's included) and the
  file itself neither owned by the daemon's user (the shell runs as that uid,
  so it could `chmod` a `0555` chain back) nor writable by it (a
  group-writable dir counts). So a root-owned `/usr/bin`, never
  `~/.local/bin` or a user-owned Homebrew. The path run is the one found on
  `PATH`, not its resolved target, so a multi-call binary (busybox's `env`)
  keeps its name. From then on every program
  the daemon spawns by bare name goes through the same lookup: `git`, `uv`,
  `osascript`, `sips`, the sandbox's own `env`/`bwrap`/`sandbox-exec`, and an
  MCP server's bare `command`; one with no safe copy fails like a missing
  program, loudly, when it is first run (`uv` is only needed by `update` and
  the boot revert, and a `uv` in chief's own `~/.local/bin` is not safe, so it
  isn't a boot requirement. With no safe `uv`, the `update` tool refuses with
  `no safe uv` before it moves the checkout; a boot revert still resets the
  code but cannot sync its dependencies, and says so in the restart notice and
  log). That covers only the
  program named: what it runs in turn
  by `PATH` (an `npx` server's `node`), and a `uv` in chief's own home, stay
  shell-writable (Limits below).
- **macOS shims.** A `/usr/bin` tool there that Xcode also ships is the
  `xcrun` shim, which finds the real program through a lookup cache in the
  user's temp dir. So for any name found in `$(xcode-select -p)/usr/bin/`
  (`git`, or an MCP `command: python3`), the daemon prefers that copy and drops
  `/usr/bin/<name>`, subject to the check above. git's shim is dropped even
  without a developer dir, leaving a Homebrew git that passes. Homebrew's bin
  dirs are writable by the
  `admin` group, and so is `/Applications` (where Xcode lives), so on a mac
  whose daemon user is in `admin` expect boot to **fail loud** (`no safe
  git`) until that user leaves the group. This path is unverified: CI runs on
  Linux, where the tests only fake the platform.

A sandbox can't tell *using* a key from *reading* it: a program allowed to use
`~/.ssh/id_ed25519` can print it. So keys in a blocked folder are used through
a broker outside the sandbox (`ssh-agent` for SSH), and a package that needs a
secret gets it daemon-side (a `${secret:name}` header, or its own MCP server),
never by reading `secrets/` from the shell.

Limits:
- **What the walls leave open.** The rest of `data/` is writable. Another local
  socket that reaches the network (`docker.sock`, say) is an exit
  unless its folder is in `blocked_paths`. On macOS every shell profile denies
  launchd job creation (`job-creation`, the way `systemd-run` is cut off on
  Linux). The offline profile also denies sockets, DNS, Apple events
  (`appleevent-send`) and LaunchServices opens (`lsopen`, which `open` uses);
  the granted profile keeps those open for the gate's approved calls. Other
  Mach/XPC services are not denied, and neither is running an app's binary
  directly (`process-exec`), so a command that makes an app act without an
  Apple event or an open is not caught by the wall; the gate's command list and
  error signature are the rest of the defence. These operation names come from
  a public list of macOS sandbox operations, not Apple's documentation. On macOS
  26.5.2, `appleevent-send`, `lsopen` and `job-creation` compile, and both whole
  profiles compile; `launchctl submit` is refused under both. A granted Apple
  event was not seen to work (see the Apple event note in the gate's list), so
  that path is unverified. A git worktree's config lives outside the code dir, so
  only a plain clone's `.git/config` is protected (the daemon's isolated git
  follows such a worktree's `.git` file to its common dir).
- **Code outside the walls that runs unsandboxed.** The shell can edit what
  chief owns outside the code dir and the listed files: shell rc files, the Python
  `uv` installed, and on a Mac that needs chief's desktop its autostart job. (The
  `chief` command, the other service files and Linux's `uv` belong to root.)
  Inside the instance, a server that loads code from a path neither under its
  package's `data/<name>/` nor named in its `command` is not covered.
- **A sandboxed shell cannot install a package**: `config.yaml`,
  `installed.yaml` and the package dirs are read-only to it, so
  `config_apply`, `registry_apply` and an `install.sh` that writes them fail.
  An install in chat goes through `write_file` / `edit_file` instead, each floor
  write carded; a step needing the network or an environment build is the
  owner's to run in a terminal (`core-skills/package-manager`).
- With `shell.sandbox: false`, or a sandbox tool missing, unusable or not
  hiding the canary, the shell runs **unsandboxed**, by the owner's choice.
  Boot then logs `shell is NOT sandboxed`, the web sidebar shows it in red,
  and the owner is messaged once each time that status changes
  (`data/state/shell-sandbox-status`). On a web-only install that message is dropped
  if no browser is connected at boot; the sidebar still shows it.
- Credentials outside `secrets/` and the blocked folders, and secret env vars
  other than the three above (a backend's `api_key_env`), are readable. So is a
  key in an MCP server's `env`: the shell of an owner's chat may read `config.yaml`.
  That includes browser profiles and the `~/.config/gh` and `~/.claude` logins, left
  open because agents work through `gh` and `claude`. Log chief into GitHub with a
  fine-grained token for only the repos it works on.
- A login folder created after boot is readable until the next restart. If one is
  a symlink, the real folder is hidden, but the shell can delete or repoint the
  link, and the next boot then misses that folder: list the real one in
  `shell.blocked_paths`.
- On Linux, `sudo` does not work inside the sandbox. Ubuntu 23.10+ restricts
  the user namespaces bwrap needs, so expect it to report unsandboxed there.

If an MCP login did leak (say, through an unsandboxed shell), `/logout` closes it
only where the provider offers revocation; otherwise it just deletes chief's copy,
and the provider's own account settings are the way.

**`CORE_APPROVED`.** `server_login` and `server_login_complete` skip the approval
card (`gate.py`): they only ever hand the owner a link or take back an address
that must match a live `state`, and the worst a hostile prompt can do with them is
send the owner login links. `gate.never` still wins.

**Audit.** `mcp_auth_needed`, `_start`, `_complete`, `_fail` and `_logout` record
the server and a short reason — never a token, a code, or a URL carrying either.
The three the supervisor writes by itself (`_needed`, `_complete`, `_fail`) are best
effort: a log that cannot be written is warned about and skipped, so a full or
unwritable disk can leave a gap there but cannot end the supervisor. `_start` and
`_logout` run on the owner's request and fail where the owner can see it.

**Static headers.** Secrets reach a header only as `${secret:name}` (env `NAME`,
then `secrets/name`). The expanded values stay out of `ServerConfig.__repr__`, a
reference that is missing or cannot be read skips just that server, and the warning
names the header, never a value.

## Scheduled shell commands — `cron/tools.py`, `tools/shell/service.py`

A `command` schedule runs arbitrary shell with nobody present, so two things hold
it:

**Creation is the only control point.** The `schedule` tool raises its own card
before the row exists — independent of the gate's approved list, and refused
outright when no asker is wired. The card renders **both** the command and the
spec through `json.dumps`, so neither can draw its own answer line and bury
the real payload around it. Creation also parses the spec (`validate_spec`) and
refuses an unparsable one *before* the card — so a forged spec never renders, and
never persists a row that would raise on every tick of the schedule loop. A row
that raises anyway (written by hand, or predating this check) is logged and
skipped per schedule, so it cannot starve the schedules after it.

**A command schedule has no network** and is never rerun with it: it calls the
shell service directly, past the gate.

## The account boundary — chief as its own system user (#286)

Chief always runs as its **own system account**, never as the owner, root or an
admin; the installer won't set it up otherwise and the daemon refuses to boot
(`install/identity.py`). `CHIEF_DEV=1` skips that for working on chief's code, and
chief can then do anything the developer can. The account is where several of the
trust claims above get teeth.

What the boundary buys:

- **Chief's shell tool and file access carry chief's authority, not the
  owner's.** "Chief made a mistake" and "the owner's home directory is gone" are
  different events.
- **The owner cannot read chief's credentials without escalating, and neither can
  anyone else.** The instance dir is in chief's home, made by chief with mode 0700.
  Nothing of it ever passes through the owner's account. The checkout is chief's to
  change and everyone's to read. The installer hands it over with root's recursive
  `chown`/`chmod` only while it is still the owner's: once chief owns it, chief could
  have planted a hard link or symlink for that pass to follow.
- **The owner picks what chief may reach.** The wizard asks two questions —
  directories to read, directories to write — defaulting to **none**, applied
  as group permissions. Only existing directories strictly *inside* the
  owner's home can be granted — judged on the resolved path, so neither `~/..`
  nor a symlink out smuggles anything in, and the home root itself, `/`, and
  every system root are refused along with it (`chmod -R g+rwX /etc` would
  hand chief group-write on `sudoers`, which is the escalation the bullet above
  rules out). The path is resolved once and that exact path is checked,
  shown and granted. A grant is refused when any directory above it is owned
  by someone other than you or root or writable by others, sticky ones
  included (that account could swap the path, or place its own target, before
  the `chgrp`), and when anything inside it would hand chief more than the
  tree: an entry you do not own, anything writable by others (`chmod g+rX`
  never removes a write bit), a socket, pipe or device, a POSIX ACL (Linux,
  refused with `setfacl -b` advice, since chmod cannot clear one), or a file
  with a hard link to a name outside the tree, in either mode: chief could
  have linked an outside file in while it could write there, and a later read
  grant after `chmod -R go-w` would otherwise hand it over (and copying such a
  file to "break the link" hands over its contents just the same — delete a
  name you did not create). Symlinks inside
  are allowed: every grant step leaves a link it meets alone (`chgrp -R -P
  -h`, `chmod -R`, `find … ! -type l`). A write grant sets setgid while no
  directory is writable yet, then adds `g+w` deepest first, so nothing turns
  chief-writable while root still has paths under it to visit; that order
  only holds inside one tree, so overlapping grants (equal, nested, across the
  read and write lists, or overlapping chief's install tree) are refused,
  judged by inode so a case-insensitive disk's two spellings still match. A tree chief
  already has write access to can never be re-granted as is — chief could
  plant a link after the check — so the owner revokes the group write first
  (`install/grant_check.py`, `grant_reason`). **Gap:** macOS ACLs are not
  visible to the check (no stdlib API reads them), so the owner must not
  grant a tree that carries one.
- **Chief cannot choose which account uninstall deletes.** The record naming
  chief's account is sealed by root outside the tree, in a directory chief
  cannot write, and uninstall re-checks its ownership, mode, link count, every
  directory above it and the recorded uid before handing a name to `sudo
  userdel` (`install/record.py`). The account's checkout
  goes with it, and `bootstrap.sh` never picks up a clone that has no account.

### What the boundary does not cover

**It is accident-scoped, not adversary-proof.** Chief owns the checkout, so it can
rewrite every file in it, `src/chief/install/` and `.git/hooks/*` included. The
`chief` command itself belongs to root. For everyday commands it switches to chief's
account before anything from the checkout runs, and it starts and stops the service
itself. Two things still run the checkout's code **as the owner**, for their sudo:
`chief uninstall`, and the installer when it is run again on a checkout chief owns.
Chief-authored code can then run with the owner's uid and cached sudo timestamp.
"Its mistakes stop at its own account" is
true; "an injected chief cannot reach the owner" is not, and this document does not
claim it.

The corollary: **treat the tree as chief's code, not yours.** Read any local
diff before running anything in that directory, the same way you would a pull
request from a stranger.

**A Mac chief with a desktop makes the Mac itself weaker.** The installer says so
before it asks to go on (`install/session.py`, `SessionPlan.weaker`):

- Screen Sharing is on for the whole Mac, not only for chief.
- A relay in the owner's login passes a second port, on 127.0.0.1 only, on to Screen
  Sharing (`install/window.py`). Any account on the Mac can connect to it, as it can to
  Screen Sharing's own port 5900, and needs a password on either. The window that opens
  at the owner's login goes there only while macOS itself listens on that port, so
  another program can't collect chief's password.
- Chief's password is in the owner's keychain, if the owner ticks "Remember password".
- Only if the owner says yes to automatic login: chief's desktop is open on the Mac's
  own screen after a restart, for anybody standing at it. Its login password is in
  `/etc/kcpassword`, scrambled but not encrypted, mode 0600 and root's. On a disk that
  isn't encrypted, whoever takes the Mac can read it. On an encrypted disk, chief's
  password can unlock it, as the owner's can.
- `/bin/bash` has Full Disk Access when chief uses iMessage. That is per program, not
  per account.

Automatic login is its own question, and defaults to no. Uninstalling undoes it, the
stored password, the relay and chief's place on the Screen Sharing list, with or without
the account. It leaves Screen Sharing and Full
Disk Access on.

- **Chief gets no privilege escalation. None, not deferred.** When it needs a
  system package it tells the owner what to run. Granting package installation
  would be root-equivalent, because package scripts run as root.
- **Chief keeps read access to the owner's message store**
  (`imessage.owner_db_path`). This is a considered trade, stated plainly rather
  than hidden: the owner runs monitors on their own conversations, and that
  access already exists today, so refusing it would forgo an improvement rather
  than close a new hole. It is read-only, and it is the one dataset the new
  boundary does not cover.

The account never changes who is `owner`. Trust is still identity-derived from
the adapter (§1): the owner is an ordinary correspondent whose handle is in
`owner_handles`, and chief's own handles in `self_handles` are dropped from the
owner's store so chief cannot mistake its own reply for input.

## The invariant list

1. **Fail closed everywhere.** Unparsed approval → deny. Timed-out card → deny.
   Second concurrent card → deny. No web password → no login and no listener.
   Lock contention → refuse to boot.
2. **`never` beats everything**, including `"*"` and any package. The safety
   floor and `gate.always_ask` beat every approval.
3. **Nothing a stranger sends ever runs a turn**, and **stranger content is never
   persisted**. **Nothing is auto-sent to a non-owner audience** — whoever
   triggered the turn — and **only the owner answers an approval card**.
4. **Without a card, only these run**: what core allows outright, approved
   tools, calls a saved rule matches, `read_only` tools, and calls a package's
   `pre_tool` hook ALLOWs — and
   a hook never sees the first three (short of a network grant) or an
   owner-only call, and fails toward a card.
5. **A hallucinated tool name never raises a card and never persists an "always".**
6. **Every executed or denied call produces an audit line**, and a network
   grant or refusal (step 9) adds its own `network:` one.
7. **Announcement failure must never break a tool call.** Budget notices and the
   restart report are likewise best-effort.
8. **`system` and `peer` senders run turns but are never published to the bus** — otherwise
   monitors trigger themselves in a loop.
9. **An unattended shell path is guarded exactly like the owner-driven one**, and
   a control card never renders attacker-shaped text unescaped.
10. **No unscoped classifier monitor ever reaches a model** — scope is checked
    before the classifier, and an unscoped row is disabled at boot.
11. **The instance, `secrets/` included, is chief's alone** (mode 0700, made by chief).
12. **Chief never escalates *on its own*.** No sudo rule, no broker, no approval
    flow — it reports what the owner should run. The boundary is accident-scoped,
    not adversary-proof: see "What the boundary does not cover".
13. **Chief never runs as its owner, root or an admin** (`CHIEF_DEV=1` aside), and a
    scripted install creates an account only where sudo already needs no password.
14. **An MCP login completes only against a live `state`.** The login flow hands
    the model no token or login link, and no `mcp_auth_*` audit line carries a code,
    token or URL. Two things sit outside that: a pasted address's single-use code
    can reach the transcript, and the file tools can read the token file itself —
    see "MCP OAuth", "Tokens at rest".
15. **A squad's edge is code.** A member takes the owner's text like any session, and
    its schedules and monitors wake only its squad; it messages outside only to answer
    one that messaged it. `lead` is set from who leads
    when the message is sent, never from its text. A leader can escalate a held call
    but never approve one.

Tests for this layer: `tests/test_gate.py`, `test_approvals.py`,
`test_audit_and_bus.py`, `test_budget.py`, `test_instance_lock.py`,
`test_auth.py`, `test_dispatch.py`, `test_owner_audience.py`, `test_peers.py`,
`test_subagents_async.py`, and for MCP logins `test_mcp_oauth.py`,
`test_mcp_oauth_boot.py`, `test_mcp_token_store.py`. For squads,
`tests/squads/test_scope_daemon.py` and `tests/squads/test_held_calls.py`.
