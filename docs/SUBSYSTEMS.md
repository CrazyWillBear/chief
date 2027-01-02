# SUBSYSTEMS — web, monitors, classifiers, subagents, peers, squads

The parts that sit beside the turn loop. For the loop itself see
[LIFECYCLE.md](./LIFECYCLE.md); for the gate and approvals see
[SECURITY.md](./SECURITY.md).

## The three-registry pattern

Three subsystems share one shape, and learning it once covers all of them:

| Directory | Registry class | Loader | Has a tool? | Validated by done-check? |
|---|---|---|---|---|
| `skills/` | `SkillLibrary` | `skills.py` | `load_skill` | no |
| `agents/` | `AgentRegistry` | `subagents/` | `spawn_agent` | no |
| `classifiers/` | `ClassifierRegistry` | `classifiers.py` | **no** | **yes** |

Each is a directory of frontmatter-markdown files, each has a `*_dir` config key,
and each is read from disk on every lookup, so an edit applies without a restart.
Only the skills index in the prompt is cached; `SkillsPoller` refreshes it about
every 5 s.

## Web UI — `src/chief/web/`

**Server-rendered shell only.** Two static HTML files (`static/login.html`,
`static/chat.html`); no template engine. All content is filled client-side by the
JS under `static/`. The only server-side substitution is `{error}` on the login page.
`assets.py` reads the files once at import and joins the JS into `/app.js` and the
CSS into `/app.css`, served as separate assets so the HTML stays cacheable.

Routes, assembled in one `Starlette(routes=[...])` block in `app.py` — `/approve`
and `/events` are built by `web/live.py`, `/policy` by `web/policy_routes.py`,
`/settings*` (a chat's settings panel) by `web/settings_routes.py` (its reads by
`web/settings_view.py`),
`/classifiers*` by `web/classifier_routes.py`,
`/squads*` and `/proxy` by `web/squad_routes.py`, the squad page's read and writes by
`web/squad_page_routes.py`, `/subagents/cancel` by `web/composer.py` (which also sends
the [message box frames](#message-box-frames)), all spliced in (#267, #265, keeps `app.py` under the
file-length cap):

The chat's settings panel (`static/chat_panel*.js`) opens beside the chat from the
header's icon. Its first level has the permission groups as chips, each removed by its
dot and added by a search beside them; what they come to "In total"; what they let
other people in the chat steer; permissions; instructions; model, asking and what is
shown; and Delete. Its second level, "Each tool", has each tool On, Ask or Off: chief's
own by what they are for, then one section per MCP server with a switch for all its
tools. A change saves at once, and one that must be agreed to is asked where it was
made.

| Route | Purpose |
|---|---|
| `GET /` | login page or chat page |
| `POST /login` | sets cookie, 303 to `/` |
| `POST /send` | `{thread, text, interrupt?}` → 202 whose body says what became of it: `queued`, `injected` (into the running turn), `command` (slash command); 400 when a new thread can't have that name; 409 with the reason when the thread is a squad's member or a finished session and the text isn't a command |
| `POST /send/now` | `{thread, text}`: move a `queued` message into the running turn (`Dispatcher.send_now`), 202, or 409 when it is no longer waiting |
| `GET /sessions` | JSON buffer list; `leader` is the leading thread of a squad's member, else null; `status` and `reason` are the chat's status ring (below); `unread` is whether the chat has news past its read mark (see [Read marks](#read-marks)); `created` is when it was made; finished sessions are left out; an iMessage row has a `name` (its Messages group name or people, or its contact name) where one exists, read from chat.db and `contacts.yaml` on each call (`web/chat_names.py`), and any chat the owner renamed has that name |
| `GET /delete` | `?thread=`, repeated for each chat: the schedules a delete of those chats would end, as `{wakes, commands, ids}`: text for the dialog, and every schedule's id by chat, which the delete sends back |
| `POST /delete` | `{thread, keep_commands?, schedules?}`: buffer deletion; only a true `keep_commands` keeps the chat's commands running, its wakes end either way; `schedules` is the `ids` the owner was shown: 409 when the chat's are no longer those |
| `POST /pin` | pin or unpin a thread in the sidebar — `{thread, pinned}`, 200/400/404 (unknown thread) |
| `GET /order` | the sidebar's own order: a list of thread and squad keys, top down; empty until something is arranged |
| `POST /order` | `{key, before, shown, pinned?}`: put a chat or squad just before another key, or last when `before` is null; `shown` is every key as the page orders them, which saves what was not in the order yet; `pinned` also pins or unpins it. Returns `{was, now}`, the order before and after; 400/404. Broadcasts an `order` frame |
| `POST /order/undo` | `{was, now, key, pinned?}`: put the order back to `was`; 409 when it is no longer `now` |
| `POST /shield` | guard or unguard a thread — `{thread, shielded}`, 200/400/404 (unknown thread) |
| `POST /read` | the owner has read a chat up to now — `{thread}`, moves its read mark and, if the chat was unread, sends a `read` frame to every open tab; 200 always (an unknown thread changes nothing) |
| `GET /settings` | `?thread=`: all a chat's settings panel shows: `notices` (what is wrong in its file and how to fix it), `finished`, `other_people`, `name` (the owner's own, else null), `made_by`, `squad`, `groups` (its permission groups, each `{name, missing}`), `steer` (`{group, words}` for each group that lets other people steer something, `{tool, words}` for each tool set to On here by itself), `tools` (each `{name, group, state: on\|ask\|off, base, holder, editable, fixed, note, groups, packaged, sends, changed}`: `group` is `Built in` or the MCP server, `groups` give it here (`packaged`: none does, and a package does), `base` is its state where the chat says nothing of it, `sends` marks Message another chat where other people write, `changed` was set in this chat, `holder` is the session that took an off tool or `owner`, `fixed` a reporting tool, always on), `services_off` (MCP servers off as a whole, each with who took it), `permissions` (`{chats, internet, files}`, each `{set, now, from}`: the chat's own setting, what counts now, and the groups that widen it; `internet` also has `unset`, why, where `shell.sandbox` is false), `instructions` (`{text, problem}`), `model`, `default_model`, `effort`, `autocompact`, `profile` (the one it picked, null to follow the default), `profiles` (every name), `default_profile`, `profile_effort` and `profile_limit` (what the profile it is on sets), `window` (its model's, null when not known), `always_here`, `ask_rules`, `auto`, `locked` (its file can't be used); 404 for an unknown chat |
| `POST /settings/<what>` | one change to a chat, saved at once: `name {name}`, `groups {add}` or `{remove}`, `tool {tools}` (each tool or `server:<name>` mapped to `on\|ask\|off\|default`, saved in one write with one question or not at all; `default` goes back to what the groups give), `permissions {chats: own\|all\|""}` `{internet: no\|ask\|yes\|""}` or `{files: own\|any\|""}`, `instructions {text, before}`, `model {model}`, `profile {profile, model?}` (pick a profile, `""` for the default, which drops the values set in the chat; with `model`, then give it that one-off model), `undo` (drop those values and keep the profile), `effort {effort}`, `autocompact {limit}` (read as `/autocompact` reads it; its 200 text is for the owner), `compact` (shorten now, as `/compact`: 200 with what it answers, "nothing to compact" included; 409 while a reply runs or when it failed), `forget {rule, list}`, `auto {auto}`, each with `thread`. 200; 400 malformed; 404 unknown chat or tool; 409 with the reason when refused, as every change to a finished chat is. `groups`, `tool` and `permissions` answer 200 with a question, having changed nothing, when other people in the chat could newly steer something, a step from Ask to On included, or, in any chat, when its commands would newly go online without asking. A change that only narrows never asks. The question names the chat, what is asked for and the tools a group newly gives, and sent again with that text as `agreed`, they save. Counts as the owner typing in the chat |
| `POST /stop` | `{thread, turn}`: stop that chat's running turn or forced compaction, as `/stop` there does, but only the one `turn` names (the Stop button in the message box, shown while the chat works; it ignores a second press within 600 ms); a `turn` frame, and each `status` frame of a running turn, carry the id; 409 when that turn is not running |
| `GET /context?thread=` | what fills a chat's context, by part; asked as its room popover opens |
| `POST /subagents/cancel` | `{thread, id}`: cancel one of that chat's running subagents; 404 for an id that is not running or is another chat's |
| `GET /prompt-files` | the Settings page's Personality & instructions section: `{soul, instructions}`, each `{text, problem}` |
| `POST /prompt-files` | `{file: soul\|instructions, text, before}`: save one, as the owner. 200; 400 malformed; 409 with the reason when refused, a file that no longer reads as `before` included |
| `GET /accessibility`, `POST /accessibility` | the owner's [motion and colour choices](#accessibility-settings): `{motion: device\|reduced, colours: standard\|red-green\|blue-yellow\|none}`. A `POST` takes either or both; 400 for anything else, 409 with the reason when it can't be written |
| `GET /profiles` | the Settings page's Profiles section: `{default, notices, shortens, models, draft, profiles: [{name, model, effort, limit, view, chats: [{thread, own}]}]}`. `effort` and `limit` are `""` when the profile sets none; `view` is `{sent, window, assumed, tokens, most}`, with `window` null when it is not known and `assumed` what is used then; `draft` is what a chat not yet stored runs on |
| `POST /profiles/check`, `/save`, `/default`, `/duplicate`, `/delete` | `check {was, model, limit}` says what a save would do and saves nothing. `save {was, name, model, effort, limit, before}` answers with a warning when the limit was lowered, and is 409 if `before` is not what the profile holds now; `was` is `""` for a new one, and a name any entry in the file has, working or not, is taken. A rename that would change agent files answers 202 with a question, having written nothing, and is sent again with it as `agreed`; a delete's question lists the files naming the profile too. `default {name}`, `duplicate {name}` (answers the new name) and `delete {name, agreed}` act at once; a delete first answers 200 with a question, and is sent again with it as `agreed` |
| `GET /agents` | the Settings page's Agents section: `{groups, profiles, default, agents: [{file, version, name, description, instructions, groups, model, extra, problem, locked, text?}]}`. `extra` holds the file's `tools`, `deny_tools` and `effort`, which the page only names; `problem` is why a spawn would be refused, and then `text` is the whole file; `locked` is why chief won't write the file (a link, or no text file) |
| `POST /agents/save`, `/delete` | `save {file, version, name, description, instructions, groups, model}` changes only what differs, `file` `""` making a new one, and renames the file with the agent (`general` keeps its name); a file with a `problem` takes `{file, version, text}` instead. `delete {file, version}`. 409 with the reason when refused, a file that changed since `version` included |
| `GET /classifiers` | the Classifiers section's state: who judges, the week's runs, `notices`, `config_version`, and a row per classifier with its `version` |
| `POST /classifiers/seen` | `{file, version}`: stop pointing out the checks an update added to that file; they go on running |
| `POST /classifiers/preview`, `/save` | a draft `{config_version, judge?, backup?, classifiers: {file: {version, …}}, agreed}`; one of the owner's own also takes `body` (its question), `answers` and `yes`, refused when a watch would then fire on something else. `preview` says what it changes and weakens. `save` answers 200 with the weaker sentences, saving nothing, until `agreed` holds them; 409 with the reason when refused |
| `POST /classifiers/restore`, `/keep` | `{file, version}`: lay down chief's wording, keeping a copy, or keep the owner's through an update |
| `POST /classifiers/create`, `/delete` | the owner's own classifiers. `delete` answers 200 with a question that names its watches until `agreed` holds it, then deletes them too |
| `GET /squads` | the squads, the model list and the finished sessions: `{models, squads: [{key, name, leader, members, members_talk, made, stopped, waiting, unread}], finished: [{thread, squad, at, shielded}], problems, proxied, outside}`, `at` in epoch seconds; `key` stays the same through a rename, `stopped` is the stop flag, `waiting` the count of the squad's cards waiting on the owner, `unread` whether its group chat has a session's post the owner has not read (see [Read marks](#read-marks)); `problems` maps a thread to why it can't `lead`, `join` a squad whose members talk, or `join_closed` one whose members don't; each squad also says whether it has `instructions`, and `proxied` and `outside` list the chats with a proxy and those with other people, which the sidebar warns of before a drop |
| `GET /squads/page` | `?squad=&posts=`: one squad for its [page](#squad-page): name, leader, `stopped`, `members_talk`, `permission_groups` (each `{name, chosen, missing}`), repo, landing, limit, `spent`, proxy, members (each `{thread, name, role, status, reason}`, as in `GET /sessions`), tasks, posts, finished sessions; `posts` sets how many posts show, up to 1000. A post is `{id, author, owner, at, text, answering}`: `owner` says the owner wrote it, and `answering` names the sessions it woke whose running turn has read it and that have not posted since |
| `POST /squads/create` | `{leader, member?}`: a new squad led by `leader`, with `member` seated in it; the reply warns when auto mode does not cover it |
| `POST /squads/add` | `{squad, session, before?, model?, effort?, temporary?, message?}`: add a session as a member, creating it if new, just before the member `before` or last; `message` starts its first turn, and a `temporary` one needs it |
| `POST /squads/place` | `{squad, session, before}`: move a member to just before another, or last when `before` is null; the leader stays first |
| `POST /squads/remove` | `{squad, session}`: take a member out; the session stays |
| `POST /squads/leader` | `{squad, session, model?, effort?, leaving?}`: hand the squad to `session`; `leaving` takes the old leader out |
| `POST /squads/delete` | `{squad, sessions?, keep_commands?, schedules?}`: delete the squad and its Instructions.md; `sessions` also deletes the chats made for it, except guarded ones, which the reply names; `keep_commands` keeps their commands running; `schedules` as for `POST /delete`, checked for every chat before anything is deleted |
| `POST /squads/post` | `{squad, text}`: the owner's post to the group chat; it wakes the sessions it names, or the leader when it names none |
| `POST /squads/read` | `{squad, post}`: the owner has read the group chat up to the post with that id |
| `POST /squads/tasks` | `{squad, number?, …}`: create a task, or change the task `number`; 409 with the reason when refused |
| `POST /squads/members-talk` | `{squad, talk}`: turn [members talk](#members-talk) on or off; `talk` must be true or false |
| `POST /squads/permission-groups` | `{squad, groups}`: the squad's starting permission groups, a list of names; an empty list clears them. 409 when `groups` is not a list of non-empty names, or a name is not a usable permission group |
| `POST /squads/repo` | `{squad, path?, landing?}`: the squad's repo and how-work-lands note; an empty `landing` clears the note |
| `POST /squads/limit` | `{squad, limit}`: the spending limit in dollars, or `off` |
| `POST /squads/instructions` | `{squad, text, before}`: save the squad's Instructions.md; an empty `text` empties it; `before` is the text the page last read; 409 with the reason when refused (the file no longer reads as `before`, over 8000 chars and longer than the file, a file that can't be read, a symlinked file or folder) |
| `POST /squads/stop`, `POST /squads/resume` | `{squad}`: stop the squad's turns, or resume them |
| `GET /proxy` | `?thread=`: `{proxy, choices}`, who speaks to the owner for a chat and who may; no choices when it can't have a proxy |
| `POST /proxy` | `{thread, proxy}`: set the chat's proxy, empty for none; 409 with the reason when refused |
| `GET /history` | transcript for one thread — tool calls collapsed to name + call id |
| `GET /history/older` | `?thread=&before=&since=`: one step of the rows a shortening folded, below the id `before`, and the `before` of the next step (null when none is left); 400 when an id is not a whole number |
| `GET /history/tool` | one tool call's args + result, fetched lazily |
| `GET /commands` | `/command` palette |
| `POST /approve` | answer a pending approval card — `{thread, answer}`, 200/409 |
| `GET /events` | SSE stream |
| `GET /policy` | a thread's resolved stream policy + provenance (override vs channel default) |
| `POST /policy` | set (or, with `policy: null`, clear) the thread's override |
| `GET /monitors` | plaintext monitor list |
| `GET /app.css`, `GET /app.js`, `GET /theme.js`, `GET /lato-*.woff2` | static assets, unauthenticated |
| `GET /oauth/callback` | where an MCP login's browser redirect lands (`web/oauth_routes.py`), unauthenticated — the link's `state` is the check, see [SECURITY.md](./SECURITY.md) |

Auth is covered in [SECURITY.md](./SECURITY.md) — the short version is that it
fails closed twice, and with no password **no HTTP listener is built at all**.

### Buffer switcher

Server side, `manager.list_sessions()` returns `{thread, channel, model, pinned,
shielded, count, last}` per thread, newest-activity first, falling back to creation time for
empty threads. `model` is the thread's override, null on the default.

Each chat is one line: a round icon, its name, its time and a dot when it has something
unread. No reply preview. The icon holds the name's first letter, or the channel's mark
for a chat other than a web one (named for screen readers).
Its buttons (`×`, pin, `⋯`) show on hover or keyboard focus. On touch only `⋯` shows:
its menu holds pin, the guard, delete and then the moves, and a pinned chat shows a pin
mark.

Each stored chat's row has a pin control. Pinned chats lead the list, and pinned
and unpinned each stay newest first; `sidebarOrder()` (`buffers_pure.js`) is the
one place that order is made, so `state.sessions` itself stays newest first.
The pin is `pinned: true` in the thread's `Settings.yaml`, so it is shared by
every device, outlives a restart and `/clear`, and goes with a deleted thread. It
is display only: no turn reads it and the agent has no tool for it. `POST /pin`
broadcasts a `pin` frame so every open page re-orders at once.

A ring around the icon shows what the chat is doing (`static/status_icon.js`): Needs you
(an open card it is showing; amber with a question badge), Error (its last turn failed,
kept until the next turn starts; red with a warning badge), Working (its turn lock is
held; a green arc, turning unless motion is reduced, shown after a second), Stopped
(in a stopped squad; grey with a pause badge), Waiting (a held card, a card shown
elsewhere, or subagents running; grey dashes) or, with no ring, Idle.
`src/chief/session_status.py` computes it in that order, with a reason;
`boot/session_status.py` feeds it from the turn lock, subagent pool, approval cards,
squads and the stored error. A `session_status` frame carries each change, and
`GET /sessions` gives the current value on load. The status and reason show in words, in one shared tip
(`#tip`), on hovering the icon or reaching its row by keyboard; Escape hides it. A
touch screen has them first in the row's `⋯` menu, and screen readers get them too.

A guarded chat (`shielded`) shows a shield by its name, and its row's `⋯` menu guards
or unguards it. See [Guarded sessions](#guarded-sessions). A verified chat (`verified`)
also has a check mark beside the shield: the shared tip says "Verified" on hover, and
screen readers get the word.

A squad is one unit in that list: a header (a fold button, its name, `+` for a new
session, `×` to delete; on touch those last two are in a `⋯` menu) over its leader,
then its members, marked "Squad leader" or "Squad member" for screen readers. A
pinned leader lifts the whole group. A member's own pin is kept but idle while it is
grouped, and applies again once it leaves.

A squad folds to its header, and stays folded in that browser (`folded` in
`localStorage`, by squad key). The folded header shows the icons of up to three of its
chats that are not idle, ranked Needs you, Error, Working, Stopped, Waiting and in squad
order within each (`byUrgency()`), then "+N" for the rest; an icon says its chat's name
and status, and opens it. The header keeps the stopped mark, shows a dot when a
chat in it has something unread, and is filled like the open chat's row while that chat
is one of its own. Beside the icons, and on a narrow screen, Stopped shows only its pause
mark and keeps its word for screen readers.

The list has two orders, and each browser keeps its choice (`view` in `localStorage`).
**Latest message** puts the newest first. **My order** is the owner's own, the same on
every device (`persistence/sidebar.py`): a list of chat and squad keys. Pinned units
lead in both. A key the order lacks shows on top, one whose chat is gone is ignored,
and with nothing arranged both orders are the same.

A row is dragged by mouse, or by a finger that holds it 0.4 s first; "Move…" in its `⋯`
menu goes through the same places with the arrow keys or on-screen buttons. **A line
moves, a box joins**, and a box counts only after a 0.35 s pause. `dropOn()`
(`arrange_pure.js`) decides what a place does for all three, and `arrange.js` sends it:

| Drag | Onto | Does |
|---|---|---|
| chat | the line at a row's edge | moves it there; across the pinned edge it is pinned or unpinned |
| chat | the middle of a chat | makes a squad led by the one dropped on |
| chat | a squad's name, leader or member | joins last, first, or right after that member |
| member | a line in its squad | reorders it; the leader stays first |
| member or leader | a line outside, or the take-out box | takes it out; the last member asks first, as the squad is deleted with it |
| squad's name | a line between units | moves the whole squad |

A move made in Latest message changes only that unit in the saved order and switches to
My order; a member taken out there leaves the view, and the order, as they are. Moves
and joins offer Undo; undoing a join sets the chat's proxy back. A drop that isn't
allowed says why on the label, from the `problems` of `GET /squads`; the server still
decides. A member dropped straight into another squad is refused (`check_free`): take
it out first.
Dragging a leader out, or deleting its chat, opens a dialog:
promote a member (only when one is left), create a new leader, or delete the squad.
Every squad change broadcasts a `squads` frame, and the page reloads the list on it
and whenever its stream opens, as a frame sent before that reached no one; an open
[squad page](#squad-page) re-reads on both too, and follows a rename.

A squad's `+` dialog can make the new session temporary, which needs a first message.
Finished sessions leave the list for a folded "Finished" one under it, newest first,
each labelled with its squad. One opens read-only: its input is hidden and a note says
when it goes. A finished chat's name stays taken until it is deleted.

Client side: every chat but `web:main` has a delete (`×` on hover, and in the `⋯` menu
on touch), on any channel, unless it is guarded. Deleting an iMessage chat warns
that one chief still watches comes back empty when someone texts it, since monitors
aimed at a deleted chat are kept. The dialog first names the schedules the delete
would end (`GET /delete`), asks about its commands when it has any, and the owner confirms
with them in view.
`Alt+1..9` opens the
Nth chat shown, from the top. A new chat is named by its first message, less what a name
can't hold (`chatKey`, `static/buffers_pure.js`), and exists only in the page until then. An iMessage group is **read-only** (input hidden,
banner shown), having no core send path. A squad member's chat shows a note that
links to its leader; its input stays, for slash commands; sending in any other chat
whose surface reaches a non-owner asks first (`send_guard`).

Main exists from the first start, and can never be deleted. `SessionManager.delete`
enforces it (`owner.deletable`), with `DeleteRefusedError`, for the page, the route,
`/session delete` and the `session` tool, whose delete of Main raises no card
(`store.delete_session` refuses it too). The route rejects an empty key (400); every refusal of `manager.delete()` (Main, a guarded thread's `ShieldedError`,
`False` for one mid-turn) surfaces as **409**. `_wipe` holds the session lock across
the store write to close a delete/clear TOCTOU, creates no session meanwhile, and
empties the live one in place, so a message that lands mid-wipe starts on an empty
history. It is the single guard shared by
the `session` tool, `/session delete`, `/prune`, and the web console, and it refuses a
[guarded session](#guarded-sessions) whoever asks. A squad's leader is refused with
**409** too, while the squad has members (see [Squads](#squads--srcchiefsquads)).

A delete also ends the chat's schedules, in the same commit: the ones that wake it
always, and the commands it made under it (`MessageStore.schedules_of`) unless the
delete keeps them (`keep_commands`). Each one ended is taken off the cron, audited as
`schedule_ended` with what it was, and a command of it that is running is ended too; a
kept command is marked `kept` and runs on with no chat. Each maker still in another chat
is told once (`schedules_ended`, `ended_schedules.py`). Before the delete goes ahead,
every surface names what would end or be kept: the web dialog asks Yes or No when there
are commands (Yes, the default, ends them; No keeps them; Cancel deletes nothing);
`/session delete`, `/prune` and `/squad delete --sessions` end them and print what
ended, unless `--keep-commands` is given; the `session` tool's delete is carded when any
would end or be kept, and takes `keep_commands` (only a true value keeps); a squad
delete does the same for each chat it takes. Each list names at most three schedules per
chat and group, then "and N more". A delete that was asked about takes only what was
listed: the page and the cards hand it the ids they named (`ScheduleNotes.ids`), and if
the chat's schedules differ by then it is refused, whole, in its own transaction
(`SchedulesChangedError`). The page then asks again with the new list; an agent is told
to call again for a new card. `/clear`, compaction and renames keep them. The weekly
cleanup of finished sessions ends them without asking, as it deletes without asking, and
then tells the owner what ended. A schedule that still runs for a chat that is gone
(from before this rule, or a command made under a chat since deleted) is named to the
owner once, with its number to end it by; nothing is deleted for it, and a kept command
is never named, since the owner chose to keep it. The notice is recorded in the owner's
main chat once a boot's resumed turns are done, or at the next boot if it can't be
(`name_left_behind`, the ids told in `data/state/left-behind-schedules-told`).

### Read marks

A chat's read mark lives on the server: `sessions.read_to` is how far the owner has read
it, and it only moves forward (`MessageStore.set_read_to`). Messages after it are unseen.
`GET /sessions` sets `unread` on a row only when `has_news` (`web/view.py`) finds a chief
text the owner was sent among them: a reply, a notice chief wrote, or a `text_owner` text
that reached the phone. A `text_owner` text counts from when its send began, kept with
the stored result (`SENT_AT_KEY`, never sent to a model), not from when chief called the
tool: a call can wait on a card while the owner reads on. A result stored before chief
kept that time counts by its call. The owner's own text, mail from other sessions, tool
calls, squad group context, a failed or unconfirmed text, text that went nowhere
(`unsent`) and the `(no reply)` placeholder of a turn that answered nothing are not news.
A new chat starts at the epoch, so its first message counts; a chat that predates the
mark is marked read at boot (`start_read_marks`).

The owner reads a chat when it is open in a visible tab with no group chat or settings page over it: once
its history shows after opening it, on clicking it again, on leaving it for another chat,
when news arrives in it, and when its tab comes back into view with news waiting. None of
these counts while the page is behind (`isCurrent` in `main.js`: its stream is down or
silent, or its history is loading or failed to load); the next history load that works
marks the chat read instead. Each read posts `POST /read` at server time, so
the mark is the same whichever tab sent it. When the mark of an unread chat moves, a
`read` frame goes out, and every open tab refetches `GET /sessions` and takes its
`unread`. On the phone, iMessage moves the mark two ways (see [LIFECYCLE](LIFECYCLE.md),
the iMessage steps): the `date_read` stamp on chief's texts, and the owner's own text to
chief, which counts as read up to when it was sent. Neither moves it past a text chief
still holds for a closed desktop; that text is news from when it was held, and reading the
chat on the page clears it. The page never guesses the dot from a `tick` or a `read`
frame: it refetches `GET /sessions` and uses its `unread`.

A squad's group chat has a mark of its own: `squads.owner_read`, the last post the owner has
read (`BoardStore.set_owner_read`), also only moved forward. News is a session's post after
it, never the owner's own. The page posts `POST /squads/read` with the newest post it has
painted while the group chat is on screen, so a post it has yet to show stays unread. A
mark that passes news sends a `squads` frame, and every open tab refetches `GET /squads`.
Like a chat, a squad from before the mark counts as read at boot.

### Guarded sessions

Nobody deletes a guarded session, the owner included, until the owner unguards it. Only
the owner may clear one, with `/clear`. The code says `shielded`, people read "guarded". It is a column of the
session's row, so a clear keeps it and a deleted session's name does not. `/session
guard|unguard <name>` and `POST /shield` set it through `SessionManager.set_shielded`;
the agent has no tool for it. Compacting, messages and squads work as on any session.

`SessionManager.delete` raises `ShieldedError` for a guarded session. `clear` takes an
`actor` (`owner`, `agent` or `schedule`) and raises it for anyone but the owner. The
default is `agent`, so a caller that does not say it acts for the owner is refused.

- `/prune` and a squad's delete spare guarded chats, and say how many.
- The weekly cleanup of finished sessions skips a guarded one, which stays listed.
- A `fresh` schedule can't be made for, or moved to, a guarded session. One whose target
  is guarded later still fires, without the wipe, and the owner is told once per daemon
  run (`cron/firing.py`).

Main and the owner's iMessage thread (`owner.owner_thread`) are guarded when their row is
made. Boot also guards any such row from before the column existed (NULL); an iMessage
row the owner has unguarded holds `false` and is left alone. Main can't be unguarded or
unverified (`SessionManager.set_shielded` / `set_verified` refuse, for the route and
`/session`), the page shows both as fixed, and boot switches back on one that was off.

### Squad page

Opening a squad's name in the sidebar (`openPage`, `static/squad_page.js`) puts its group
chat in the middle, with the chat's own message box, and makes the side panel the squad's.
A squad whose members can't talk to each other has no group chat: its leader's chat is in
the middle instead, and the box, and a line under it, name the leader as the receiver.
`switchTo` returns to a chat, and the panel with it; the panel stays open or shut from one
to the other. The page reads `GET /squads/page` and re-reads on the `squads` frame, on a
member's `activity` and `tick`.

- **Top bar:** the squad's name, its leader and spend, and Stop or Resume.
- **Waiting on you**, between the top bar and the chat, so it shows with the panel shut:
  why the squad is stopped, mail the wake limit holds, members an error ended, paused
  pairs and open cards. In the leader's chat its own cards and error are left to the chat.
- **Group chat:** posts as chat rows; scrolling up loads older ones 50 at a time, and a new
  one is followed only from the bottom.
- **Panel**, under tabs: Tasks (columns by status, Waiting shown once there are tasks,
  Cancelled only when one exists; a task opens to its result and notes, newest last, and
  its form adds a note); Members (each with the status and reason its sidebar row has; each
  links to its thread; finished temporary sessions are folded below, read-only); Direct
  messages; Settings (the [members talk](#members-talk) switch, the starting permission
  groups, the squad's Instructions.md, repo, how-work-lands note, spending limit, and the
  leader's proxy).

The sidebar shows a "Stopped" tag on the squad, and a dot for a group chat with news.
The message box keeps one unsent text for the chats and one for each group chat
(`useBox`, `static/send.js`), so words meant for one session are never posted to a group.

**Starting permission groups** are the names of the permission groups (see "Permission groups" in CONFIG.md) a new member starts with. The owner ticks them in Settings, which says they are for new members only: those already in the squad, and a chat that already exists and is added, keep what they have. When an agent adds such a chat and it has more than the ticked groups cover (a group, a tool switched on, its own `permissions`; `ToolSets.beyond`), the owner gets a card naming what is past them first, and `chat_setup`'s card says it too; a chat with other people may always have `texting`. A member the owner makes gets the ticked groups as its `set`. A member an agent makes never starts with more than the ticked groups: it gets those its maker has too or is offered every tool of, and those of its maker's own that they cover (every tool, and no wider permission), plus its maker's `off` and none of its `on`; an agent with neither is refused and nothing is made. `chat_setup` making a new member chat likewise refuses a named group the ticked ones don't cover; with none named, or `texting`, it starts on `texting`. The owner can give any member more in its settings, and nothing cuts that back. A group that no longer exists is marked on the page and refuses a new member until it is unticked or restored, and the owner is told when an agent tried. A rename or delete on the Permission groups page follows into every squad; a delete that takes a squad's only group puts the page's replacement there. With none ticked, a squad makes members as before.

Each section repaints only when its data changed (`sectionChanged`), so a refresh never
wipes a draft; a settings form resets only after its save succeeds. Opening another
squad blanks the page and disables its controls until that squad has been read
(`clearPage`), so one squad's settings can't be saved onto the next. Posts and task text
go through `setMarkdown`, which builds nodes and never uses `innerHTML`, so HTML shows
as text.

The sidebar and the page can't disagree about a status: both routes take it from
`SessionStatuses.listing()`, and the page draws both from its one copy (`statusOf`).

A `#N` in a post or task links to task N (`taskRefs`, `static/squad_page_pure.js`).

In the group chat's message box, typing `@` offers the squad's sessions and `everyone`
(`static/squad_mentions.js`), but not `owner`, which wakes nobody. The popup is the
composer's own (`completion`, `static/main.js`). A line under the box says whom the
message will wake (`wakeHint`), and names stand out in the posts. The page reads names
by its own copy of the rules in `squads/mentions.py` (`mentionRefs`,
`static/squad_page_pure.js`); a test holds the two to the same answers.

New posts show as they are made. The owner's own say "You", by the post's `owner` flag;
what the sessions read still says "the owner". A post says which of the sessions it woke are working
on an answer (`paintAnswering`). The server decides that: a post's `answering` in
`GET /squads/page` names the sessions it woke whose running turn has read it and that have
not posted since, so a reload shows the same. An `activity` frame makes the page re-read
as a turn starts, reads posts and ends. A session that posts after a message came but
before reading it is not named: the mark can be missing in that rare case, never wrong.

### Live stream

The fan-out is `ObserverHub` (`hub.py`), a core seam decoupled from origin
channels and the monitor bus: `listen(thread)` registers a per-client queue
(`None` = coarse-only), `drop()` unregisters, `broadcast()` pushes a frame to
every client, `to_watchers(thread, frame)` pushes only to clients watching that
exact thread. `App.stop()` calls `hub.close()`, which pushes a `closed`
sentinel that terminates the SSE generator; a `finally` always drops the queue
on disconnect. `/events?thread=` subscribes to the hub, not the adapter.

Two frame shapes reach the browser:

- A **web-origin** turn streams `delta`/`final` frames — `WebAdapter` (the
  origin channel for `web:` threads) calls `hub.to_watchers` from its
  `send`/`send_delta`, reaching only the client tapped into that thread. Its
  `inbound` (at turn start, or when the turn takes an injected message or reads mail;
  `group` as in a [history row](#the-group-chat)), `tool` and
  `thinking` frames come via `Dispatcher.tapped()`, as for any thread.
- A **slash command's answer** is a `command` frame (`{thread, command,
  text}`) via `tapped()` on every channel, never a `final` — so the client
  can't mistake it for a reply a running turn is streaming. Web sends it
  nowhere else; other channels still reply through their adapter.
- A client **tapped into** any other thread also gets that turn's
  `inbound`/`delta`/`tool`/`thinking`/`final` frames via `Dispatcher.tapped()`, which
  checks `hub.is_watched()` before calling `to_watchers` — cheap for a thread
  nobody is watching. Out-of-turn cards (see Approvals surface below) reach a
  tapped thread the same way. **Every** completed turn, on every channel, also
  emits one coarse `hub.tick()` frame (`{type, thread, channel, preview}`) so
  the cockpit can track a thread it isn't tapped into (sidebar reorder/unread)
  without mirroring its whole transcript.

A `tick` bumps the thread to the top of the sidebar and reloads `GET /sessions`, whose
`unread` (see [Read marks](#read-marks)) sets the dot; an unknown thread gets the same
reload. The page shows no `preview`.

A squad's own sessions also send an `activity` frame (`{type, thread}`) when a turn
or a tool call starts or ends, and when a turn has read mail or posts, so an open squad
page re-reads. The hub sends it only for squad sessions (`boot/squads.py` `seen`): any
other would reach every client.

### The message box and the line above it

`static/composer.js` draws the two controls under the typed text from the `composer`
frame: the model with its profile and effort, and how much room the chat has left (the bar fills as
the room is used, and at 10% or less it says "shortens soon"). Each opens a `popover`.
A change of profile, model or effort goes to `/settings/profile`, `/settings/model` or
`/settings/effort`, the routes the side panel uses, and both are drawn from the frames,
so they agree. The profile picker is one piece of code for both (`fillProfiles` and
`profilePick`; its words are in `static/runs_pure.js`). "Other model…" saves nothing
until a model is chosen, which then leaves the profile. Shortening asks
once, then posts `/settings/compact`. A chat that is not made yet shows the defaults
(`draft` from `GET /profiles`) and an unknown room; a finished chat says what it ran on as plain text;
one that can only be read keeps both controls under its note.

Opening the room's popover asks `GET /context?thread=` for what fills the chat, and an
open one asks again once the total drops or the limit changes:
`{parts}`, the estimated tokens of each part that has any (`prompt`, `files`, `notes`,
`tools`, `people`, `replies`, `results`, `summary`), or null for a chat with no room to
show (`Session.context_split`, `agent/context_parts.py`). The page scales them to the
total it shows (`roomParts`); their colours are the `--part-*` variables in `app.css`.
Measuring calls no model and runs no hook, so hook blocks that are not saved, and the
first-chat setup text, count only once a turn since boot has sent them. Where the message budget is the nearer limit, only
the messages it counts are parts.

`static/subagents.js` draws the line above the box and the list it opens from the
`subagents` frame. A row is built once and then only rewritten, so the list keeps its
order, its open rows and the focus. Everything a subagent wrote is set as text. Cancel
asks once and is gone as soon as the run has an `outcome`. A card asked by a subagent
names it, from the frame's `subagent`. A squad's group chat has neither. What both say
is worked out in `static/composer_pure.js`.

### Message box frames

`web/composer.py` sends two more frames to the pages watching a chat, both when its
stream opens and then only when they differ from the last sent. They reach the owner's
signed-in page alone, never a chat or a subagent.

- `composer`: `{thread, model, default_model, running, spent, effort, effort_now,
  effort_source, effort_sent, models, room, finished}`, plus `profile`, `profiles`,
  `default_profile`, `profile_effort`, `profile_limit` and `autocompact` (the chat's own
  limit), named as `GET /settings` names them. `model` and `effort` are the
  chat's own, null when it follows the default; `running` is what a turn would run on
  (the downgrade once `spent`, null when a spent budget refuses turns); `effort_now` is
  the effort it would run on, and `effort_source` is `chat` for its own, else
  `default`, `profile`, `config` or `built-in`; `models` is `[{name, effort, fits}]`, `effort` false for one sent
  none, `fits` false when this chat would be shortened before running on it; `room` is
  `{used, limit}` in tokens against whichever of the
  chat's two limits is nearer (`Compactor.room`; the token limit where the message
  budget has too little history to shorten), null for a new or finished chat. It
  is read again when any chat's turn lock is taken or let go, and when a model, effort
  or limit is set (`SessionManager.set_on_tuned`).
- `subagents`: `{thread, subagents}`, the chat's runs in the order they started:
  `{id, name, task, status, outcome, started, ended, model, effort, groups,
  last_message, tokens, cost}`, times in epoch seconds. `status` is `needs_ok` while a
  card of the run waits on the owner, else `outcome` once it ended, else `queued`,
  `working` or `asked`. `outcome` is `finished`, `failed`, `timed_out`, `cancelled`,
  `budget` or `squad`. An ended run stays until the owner's next message in the chat
  (not a slash command), a clear or delete, or a restart, and only the newest 50 ended
  ones per chat stay, one with an open card apart; none of this is stored.

### Accessibility settings

The Settings page's Accessibility section. chief keeps both choices
(`web/accessibility.py`), so they are the same on every signed-in device; light or dark
stays with each browser. The page is sent with them on its `<html>` (`data-motion`,
`data-colours`), so it first draws as chosen; an already open page picks up a change made
elsewhere at its next reload, or when Settings is opened. The login page gets
`data-motion` only.

- **Motion.** "Same as my device" leaves it to `prefers-reduced-motion`. "Reduced" stops
  every animation and transition whatever the device says, and `pointer.js` neither pulls
  a magnet nor grows a fill from an edge: a hover highlight just appears.
- **Colours.** Standard, red-green (protanopia, deuteranopia), blue-yellow (tritanopia)
  and no colour (achromatopsia). A scheme is the values of `--bad`, `--ok`, `--need` and
  the eight `--part-*` colours in `app.css`, light and dark (No colour adds a
  `--part-edge` rim in dark); `tests/web/test_colour_schemes.py` holds each apart under a
  simulation (Standard's parts for full colour vision and all three) and its text at 4.5
  to 1 on the page. On a button filled by hover or opening, status words turn ink,
  since their colour is too faint there. Link and permission group colours stay.

Colour is never the only sign, in any scheme:

| Shown by colour | Also says it |
|---|---|
| a chat's or subagent's status ring | its badge or ring shape, and the status in words (tip, screen readers, the subagent list) |
| the connection dot | "Connected" or "Reconnecting…" |
| the sidebar's boot check, the login error | the sentence itself |
| a failure notice or a settings warning | a ⚠ mark and the sentence |
| a low room meter, bar and button | "shortens soon" and the percent |
| a context bar part | the list's names and sizes, and the part's own label when pointed at or focused |
| a subagent's "Needs your OK", "Failed", "Ran out of time" | those words |
| On, Ask and Off, and a tool's "ask" count | those words |
| a box asking for a yes, or warning about other people | its text |
| "Not saved" on the settings button | those words |
| where a dragged row may not drop | the words carried with the row |

### Approvals surface

Cards mirror to the dashboard (#267). `card_surface` sends the question on the
channel of the thread the card shows in (its own, a squad member's leader's, or a
proxy's) *and* calls `dispatcher.tapped()` with an `approval` frame (with the card's
`id` and, from `card_frame.py`, the parts the web card shows: `tool`, `title`, `args` as
name and text pairs, `note`, `always`, and for a `reply` `to`, its chat, which the page
names as the sidebar does, and for a subagent's call `subagent`, its `{id, name}`), so a client tapped into that thread renders it
as a card with approve/always/deny buttons and a reason field — not as ordinary chat
text. A button `POST`s `/approve` (`{id, answer, reason}`), which calls
`ApprovalBroker.answer`: first answer wins and the loser gets a no-op (409).
`approval_resolved` clears the card. A client that taps into a thread *after* a card was
raised still sees it — `/events` replays `ApprovalBroker.pending(thread)` on connect —
and an open card survives the transcript's re-renders. `/approvals` in Main sends
Main's watchers an `approval` frame for every open, unheld card, with `from`, its chat
(`approvals_command.py`); `card_surface` also tells Main of every card that closes.
Those frames are not replayed, so a reload leaves Main with its own cards only. A web or iMessage thread's gate
card blocks no turn; see [SECURITY.md](./SECURITY.md#approvals--approvalspy).
"Always here" rules live in the chat's `Settings.yaml`; see
[SECURITY.md](./SECURITY.md#persisting-always).

### Serving

`WebServer` wraps `uvicorn.Server` and runs it as an `asyncio.Task` **inside the
daemon's own event loop** — no separate process. Lifecycle is owned by the
daemon. Both server fields are `| None` because the web UI is optional.

`view.py` maps stored wire messages to display rows: a text row (`{role: owner|
chief, text}`, relabeling `user`→`owner`/`assistant`→`chief`; the text is the
stored `content`, which never carries the model-facing arrival stamp — the
client matches a pending message to its stored row by exact text) and, for each tool
call an assistant message made, its own collapsed row (`{role: tool, call_id,
name}`) — no args or result, so tool output never inflates the row list —
preceded by a `{role: thinking, text}` row when the message stored reasoning
(sent inline, so a reasoning model's rows do grow with its thinking). System
prompts and empty turns drop out.

Client side, a run of tool calls and thinking renders as one folded line saying
what was done ("Read a file, ran 2 commands"); it opens into its steps, and each
step into its arguments and result. The transcript on screen is a copy of
`/history`: the client subscribes to `/events` first and loads history once the
stream is open, holding frames back until it is painted, and compares the two
again after every turn's tick, repainting only when they differ. `/events` opens a
thread's stream with a `status` frame (is a turn running, and its id?) and repeats it when
quiet; a client that hears nothing for several beats reconnects. A slash command,
its answer, and an error or notice are never stored, so the client keeps them as
client-only rows, anchored by stored-row count and re-placed after each repaint
(dropped once the transcript shrinks past them). `uv run python -m
tests.web.preview` serves the UI on scripted data, with no daemon or model.
`find_tool_call` looks
up one call's args + result on demand for `GET /history/tool`; a result that
hasn't landed yet (call committed, its tool-role message not — mid-turn, or a
crash `SessionManager` hasn't repaired yet) reports `pending`, and a call id
absent from the transcript altogether reports `pending` while the thread is
mid-turn or `compacted` once it isn't. A call that a shortening folded is still found.

## MCP client — `src/chief/mcpclient/`

`McpManager` (`manager.py`) owns one `Supervisor` task per server and registers
what each discovers as `mcp_<server>_<tool>`. The pieces, each small on purpose:

| Module | Job |
|---|---|
| `config.py` | `ServerConfig` and the strict parse of one `mcp_servers` entry; a bad entry skips only that server |
| `headers.py` | `${secret:name}` expansion for static headers |
| `supervisor.py` | the connect / reconnect loop, and parking on a login wall; releases a tool call whose connection died |
| `transport.py` | opens the stdio or streamable-HTTP transport and a session on it |
| `oauth.py` | `OAuthBroker`: per-server state (`connecting`, `connected`, `needs_auth`, `disabled`), provider construction, the owner's start / complete / logout, and the supervisor's pickup and ending of a `/login` attempt |
| `oauth_flow.py`, `oauth_notice.py`, `oauth_types.py` | the SDK provider and its redirect/callback pair; the once-only "needs login" notice; shared types |
| `token_store.py` | `secrets/mcp-oauth/<server>.json`, the SDK's `TokenStorage` |
| `auth_tools.py` | `server_login`, `server_login_complete`, `/login`, `/logout` and the pre-turn hint |
| `../boot/mcp.py` | boot phase: the parsed configs, the broker, and the manager (`build_mcp`) |
| `../reload/` | `reload` and `/reload`: what would change and its card (`plan.py`), then asking, preparing and swapping (`reloader.py`), between turns (`restart/quiet.py`) |

`McpManager._register_tools` registers only the tools that pass the server's
`include_tools` / `exclude_tools` globs (`ServerConfig.tool_enabled`); a filtered
tool never reaches the registry, so neither its spec nor its dispatch exists.

Servers can change while chief runs. `McpManager.prepare` connects a new or changed one
beside those that run and shows none of its tools; `swap` then puts it in, takes others
away and brings what is recorded of their tools along (the registry, the gate's server
table, the opt-in sets and the groups' list of opt-in servers) in one step that never
waits. Nothing changes if a server can't start. A tool name a server has stays with it, on
a swap as on a reconnect; only at boot does the last one take it. Once that server is
removed or stops listing the tool, the name can go to another that lists it, and a saved
"always" for the name then covers that one. A call to a removed server's tool gets an error that says so. An `auth: oauth` server can be
added or removed, but not prepared beside itself, as logins are kept by name.
`McpManager.failed` has the reason for each one that did not start.

An `opt_in: true` server's tools do register, and their names go into a shared
set (`SessionManager.mcp.opt_in`); every MCP tool's name also goes into
`SessionManager.mcp.registered`. Every session's dispatcher (`boot/app.py`
`tools_factory`) is wrapped in `mcpclient.manager.McpVisibility`, which drops a
tool from `specs()` and refuses it in `dispatch()` when the thread's hide globs
match it (registered MCP tools only; refused as plain "not available"), or when
it is in the opt-in set, matches none of the thread's opt-in globs and is named by none of
its permission groups (`ToolSets.names_tool`, by name, server or that server's prefix). Hide
wins. Both glob lists live in the thread's `data/sessions/<thread>/Settings.yaml`
under `mcp: {shown, hidden}`: `shown` from `session action=mcp`, `hidden` from
`session action=mcp_hide`, which raises its own approval card through
`gate_surface.approval_asker` before a change. `agent.mcp_globs.McpGlobs` loads
them when the thread's session is created, reads them live on every model call,
and writes the file before it changes its live copy (`persistence/session_files.py`).
Until that session exists, `McpGlobs` answers from the file, so the web chat's settings
panel shows what the first turn will be offered.
`SessionFiles` caches each file until its mtime or size changes, so a write
keeps a hand edit; the live globs pick it up after a restart or `/clear`. An agent file-tool write to a session's `Settings.yaml` or
`Instructions.md` is on the safety floor (`CoreRules.sessions`), so it always
raises an owner-only card that no saved rule, auto mode or `pre_tool` hook can
clear. `session action=mcp` and `mcp_hide` write the key themselves, after an owner
approval card of their own (`agent/mcp_hide.py`), whichever session they are for. A
subagent is built with its parent's
`thread_key`, so it inherits them. See [EXTENDING.md](./EXTENDING.md).

A session is offered what any of its permission groups allows, and in a chat with other
people the MCP tools a package gives it (`chat_tools`), less what is off
(`agent/tool_sets.py`; the groups and keys are in [CONFIG.md](./CONFIG.md)). `ToolSets`
reads `server:<name>` entries against the gate's live `mcp_servers` map, and
`HookRegistry.tool_lists` holds the groups packages register. The owner changes groups on
the web UI's Settings page: `web/permission_groups.py` has every rule (the order shown is
in `web/group_order.py`), saves with
`config.edit_tool_profiles`, and applies with `ToolSets.set_profiles`, whose live `lists`
subagent spawns read too. A rename or delete moves chats, agent files and squads
(`web/group_moves.py`). Squads are in the database, so the route writes them first, with
the squad lock held, then runs the file changes, and puts the squads back if those fail.
`session action=tools` narrows the offer, in the `Settings.yaml` `tools` block. `take` gives a
free tool to the caller and `give_back` returns one the caller holds. A squad member's
tools are changed only by its squad's leader; any other chat's only by the session that
made it, and only while that maker is not a squad member. A guarded chat refuses it, and
a caller named `owner` is refused. A tool the owner switched off is held by `owner`, so
no session can give it back. A tool whose holder is deleted, or can no longer change the
chat, can be given back by a session that can. The target is told once, in one note.
A session made by `session create` or by a squad copies its maker's `ask` rules, `tools`
block and hidden MCP globs (`limits_of`, `copied_limits`, `set_limits`): a maker
whose file cannot be read, holds a bad limit, or a limits copy that cannot be saved, makes no session (the new folder is removed; an existing chat is
never written into). A maker with other people in its chat makes only chats with other
people, and its permission groups, even the default, are written into the new chat's `set`.
Its `unasked` is not copied: that clears sends to the owner's chats.
An owner's chat makes one with other people on `texting` alone, with only `off` from its
block. A member a squad makes under starting permission groups gets as its `set` only what they and its maker both cover, with the maker's `off` and no `on`. `session create` with no `channel`, asked in an iMessage chat, makes a web chat
unless the key is a phone number, an email address, a business (`urn:...`) or a group id
(`policy.is_address`); a named SMS sender looks like a chat name, so its chat is made only when it writes.
A `session` delete of a chat that has `ask` rules or owner-held tools, or a permission group,
that a chat its maker makes again would lack is carded (`agent/wipe_card.py`): the two
chats' offers are compared through the configured groups. A clear is not. Any delete
withdraws the chat's open approval cards without a message and saves nothing from them
(`approvals.drop`); an answer already in flight can still save its rule.
`OfferScope` (`tools/registry.py`)
asks `ToolSets.admits` at each call, so a change applies to the next model call.

A server opted in with `session_context: true` registers its tools `wants_context`:
the handler `McpManager` builds takes chief's injected `context` off the arguments
and sends it as the call's `_meta` (`chief/thread`, `chief/channel`), through
`Supervisor.call`. A subagent's call carries its parent's
session (`subagents.SubagentScope` hands the run's context to `send_msg` and `mcp_*` tools only).
Off by default; see [EXTENDING.md](./EXTENDING.md).

Every `auth: oauth` connection is **passive** (boot, reconnect): the SDK's provider
connects with a good token, refreshes a stale one, and only a real auth failure
reaches its redirect step — where it raises `NeedsAuth` and parks the server. A
`/login` arms one **interactive** attempt instead: the redirect step sends the link
to the asking conversation (the owner's primary surface when that one reaches a
non-owner) and the callback step waits (ten minutes, bounded) for the browser's
address. Only a genuine auth failure parks a server. A network error
never reaches the redirect step, but a 5xx or 429 from the token endpoint would —
the SDK reads any non-200 refresh as a refusal, drops its tokens and sends the next
request bare into a 401 — so `oauth_flow.py` subclasses the provider to raise on
those before anything is dropped: the connection fails the ordinary way (backoff,
no notice) with the stored login intact. A `/login` that meets one reports it and
sends no link.

The SDK restores stored tokens without their expiry, does not refresh on a 401, and
does not restore what its discovery found — so the first refresh after a restart or
reconnect would post to a guessed `<server origin>/token` (the refresh token and
client id sent to a host the server never named) instead of the token endpoint it
advertised. `token_store.py` stores that discovery with the tokens and puts it and
the expiry back on each fresh provider, and keeps a refresh token a refresh response
omits; together that is what makes a restart not cost a login.

The SDK also trusts a token to the second, and a 401 sends it straight to the login
step: a call sent just before expiry — or after the server dropped the token early,
or with no `expires_in` at all — would park a server whose refresh token still works.
So `token_store.py` lets a token go a minute early (half its life when shorter) and
stores that value, and a passive wall with a refresh token on file earns one retry
before it parks: the supervisor has the broker push the stored expiry into the past
(`force_refresh`) and reconnects once, so the new provider refreshes first. A refresh
the server really refuses meets the same wall and parks the server: one extra refresh
request, no loop. The dead connection is held until that settles (`Supervisor._retrying`),
so a call in flight on it still learns `needs login` when that is the answer.

Each provider gets a store that stops writing once `/logout` bumps the server's
generation (`ServerAuth.generation`). The connection a logout ends sends its goodbye
through the OAuth client and may refresh first; without that gate the refresh would
write the deleted login back.

The supervisor never dies of a file it cannot write. It records a wall and a
connection from inside its own failure handling, so a write that raised there (a
file left owned by another user, a full disk) would end it silently: the server
neither connected nor parked, and every later `/login` timing out. Each such write
is best effort — logged with its file, then skipped: the notice flag set stays
authoritative in memory for the run (a restart may repeat a notice, or skip one the
file never recorded), `force_refresh` declines so the server parks as it would have
without the retry, and the supervisor's own audit lines (`mcp_auth_needed`, `_fail`,
`_complete`) can go missing. The owner's `/login` and `/logout` audit lines are not
best effort: they fail where the owner sees it.

## Monitors — `src/chief/monitors/`

A monitor is a persisted, agent-created event subscription: watch a channel,
evaluate a predicate per event, wake a thread on a match. The wake target is
**decoupled** from the watch target — a monitor created in one thread can watch a
different channel.

Stored as `MonitorRow`: `id`, `description`, `watch_channel`, `wake_channel`,
`wake_thread`, `predicate` (JSON), `enabled`.

### Three agent-facing predicate forms, two internal kinds

`instruction` is **sugar** that lowers to a `classifier` predicate. Internally
only `code` and `classifier` exist.

| Agent form | Lowers to |
|---|---|
| `pattern` | `{kind: code, field, pattern}` |
| `instruction` | `{kind: classifier, ..., fire_label: "YES", instruction, scope}` |
| `classifier` + `fire_label` | `{kind: classifier, classifier, fire_label, scope}` |

`fire_label` may be left out when the classifier's file names its yes answer
(`counts_as_yes`). The gate then waits for what the file names at that moment, so the
owner can rename the answer without touching the monitor.

Both classifier forms carry a `scope` — `{sender}` or `{thread_key}` — checked
in `MonitorRouter.on_event` **before** the gate, so an out-of-scope event never reaches the
model. The pattern form takes none. That is a prompt-injection boundary, not an
optimization: see `docs/SECURITY.md`.

Evaluation in `MonitorGate.evaluate` (`monitors/gate.py`), once per event over
every in-scope monitor, routed by `MonitorRouter` (`monitors/router.py`):

- `code` reads **exactly one** payload field (default `text`) and runs
  `re.search(pattern, value, re.I)` — locally, no request.
- If any `code` matched or any `classifier` is in scope, the event's chat log
  (`monitors/wake.py`: the event plus up to 8 earlier lines of its thread, chief's
  own included) goes to the injection screen in **one** call carrying a `judge_<id>` Choice per
  classifier monitor whose judge is on `jev` (its definition prompt plus the
  instruction). A judge that request did not answer — the screen or the judge is on
  another model, or TypeSafe failed — runs on its own
  (chat log with the instruction prepended for the sugar form). A monitor fires
  iff its label equals `fire_label`; one judge raising skips only that monitor.
- Unknown kind never fires.
- A flagged or unscreenable event fires **withheld** (every non-owner line's
  text replaced). The screen is skipped only when every judged line is the
  owner's or chief's own. See SECURITY.md "Injection screen".

### What a wake carries — `monitors/wake.py`, `history.py`, `transcript.py`

A wake is the watched thread as a chat log, read from the channel's own record
when it has one (`HistorySource`; iMessage reads `chat.db` by chat identifier,
`monitors/imessage_history.py`), else the event alone:

```
thread chat123: 2 new since you last looked (▶ marks new; "you" is you)
people: Will (owner) = +1555…; Henry = +1555…
5:01 PM  Will (owner): "Brady which frat?"
5:02 PM  you: "SAE vs DTD is a real one"
▶ 5:04 PM  Henry: "Ur an idiot chief"
```

- **Since the last wake.** `SeenCursors` (`data/state/monitor_seen.json`) keeps, per
  monitor *and watched thread* (store + thread key, since ids are per-store
  ROWIDs), the newest line its last wake showed, so lines a judge let pass and
  lines said while chief was down ride the next wake. A line a wake already
  showed (a burst read in one go) never wakes that monitor again. The event
  names its store and row (`Message.store`/`rowid`, in the bus payload), so
  only that store is read and the event is found exactly. Retarget and delete
  drop a monitor's cursors.
- **Read only when something can fire.** No regex hit and no judge in scope:
  the thread is not read at all. A monitor with no cursor
  (first wake, or its wake session was cleared/deleted — `forget_wake`, via the
  manager's wipe callbacks) also gets 10 earlier lines.
- **Who said what is set by chief.** `you` is chief's own send (`is_from_me` in
  chief's store); names are the roster's first name (full name on a clash);
  `(owner)` comes from the handle, never the roster file; an unknown handle is
  shown stripped to handle characters. Text is a JSON string, so a newline in a
  message can never start a forged speaker line.
- **Nothing unscreened.** Any untrusted line in the wake that was not in the
  judge's screened window (e.g. one a non-matching `code` monitor skipped) is
  screened by the wake itself first.
- **Photos.** The owner's photos in the shown lines ride the wake as
  `Message.attachments` (read `[photo]` in the log); anyone else's read
  `[photo, not shown]` and are never loaded (SECURITY.md).

**`MATCHABLE_FIELDS` is `("text", "sender", "thread_key")`** and is validated at
create time. A field outside that set would match `""` forever and never fire
(issue #235). Note `text` is the bare message body and **never includes the
sender**, so matching a contact requires `field="sender"`.

Create-time validation also requires exactly one of the three forms, a
description, a context, `fire_label` with a `classifier` that has no `counts_as_yes`, `field` only on the
pattern form, a scope on the classifier forms only, and that the named
classifier **exists and declares that label**.

### There is no scheduling

Monitors are purely event-driven. `MonitorService` subscribes to the bus, so
evaluation happens synchronously inside `EventBus.publish`. Time-based waking is
a separate subsystem: `src/chief/cron/`.

Each event re-reads `list_enabled()` from the DB, so monitor changes take effect
immediately without a restart.

### The self-wake loop is cut in two places

1. `MonitorRouter.on_event` returns immediately when `sender == "owner"` — owner messages
   already dispatch a turn on every channel, so firing on them would double-wake.
2. `MonitorRouter._send` wakes with **`sender="system"`**, which the dispatcher refuses to
   re-publish to the bus.

Strangers — published but never dispatched — are the intended trigger. That is
the complement of the dispatcher's stranger path, and it is what lets notify
policy be agent policy rather than hardcoded code.

Error isolation is two-layer: a classifier raising is caught inside the per-monitor
loop so it can't abort siblings, and the bus wraps each handler too.

### Tool surface

One `monitor` tool with an `action` enum of `create`/`list`/`delete`,
`wants_context=True`. Defaults come from context: `watch_channel or
context.channel`, `wake_channel=context.channel`,
`wake_thread=context.thread_key`. All failures return `"error: ..."` strings
rather than raising — this file is the reference pattern for new tools.

## Chats with others — `src/chief/chats/`

`chat_setup` (`start`/`stop`) gives a person or group a chat of its own, after one owner
card that says what is new, kept or changed. `ChatSetup.plan` works all of it out and
refuses what can't be done before the card; `carry_out` plans again under a lock and stops
if anything differs from what was approved. Then, in this order:

1. **Session**, by `create_made`; one there already is kept.
2. **Tool list**: `texting` or the group named; an existing chat keeps its own unless one
   is named. A new chat joining a squad can't be given a group the squad's starting
   permission groups don't cover. Its own `on` tools and `permissions` stay either way, so the card shows them
   and counts them in what people there could steer. The same goes for the
   `permissions` a new chat gets: only those copied from its maker (`copied_limits`).
3. **Name**: a person with none gets a line in `data/contacts.yaml`, which the page and the
   wakes read. A group keeps its Messages name.
4. **Monitor** on the chat's `thread_key`, waking its session. An enabled one for that chat
   alone (`predicate.watches_only`) is reused, and re-pointed if it woke another session;
   its description then becomes the usual one. The card quotes the old description and a
   judge's classifier, fire label and instruction, and it is re-pointed only while it
   still holds what it did when the card was made.
   Its description never holds a group's name: people in the group choose it, and a wake
   shows the description outside the untrusted frame.
5. **Squad**, if named: the caller must lead it. Last, since taking a squad's only member
   out again would delete the squad.

A failed step undoes the earlier ones in reverse, and the error names any it could not. A
stopped turn doesn't cut it short; a killed process does, and calling the tool again fills
in the rest. Afterwards the packages' `chat_ready` hooks run, which undo nothing: the owner
is told which failed ([EXTENDING.md](./EXTENDING.md)).

`stop` deletes the monitors for that chat alone that wake its session, with no card. The
chat, its history and its squad place stay.

A channel supplies a `ChatChannel` (`channel.py`): how to find a person or group, the
predicate that watches one, the tool that answers there, and how to save a name. iMessage's
(`src/chief/imessage_chats.py`) is the only one, so the tool exists only where
`imessage.enabled` is on. It finds groups in chief's own `chat.db` alone, as chief can't
send to one it isn't in.

## Classifiers — `src/chief/classifiers.py` + `classifiers/` (seeded from `core-classifiers/`)

An internal categorical-label operation over the model seam. **Internal only —
there is no agent-facing tool.** Core services call one by name.
Monitors are the canonical consumer.

`ClassifierDef` is a frozen dataclass: `name`, `description`, `labels`, `prompt`,
`model | None`, `scores`, `checks`, `counts_as_yes | None`. A file that cannot be read or parsed (a non-list
`labels` included) is skipped with a warning naming it; asking for it by name then
finds nothing, so the screen and auto mode fail closed.

### Two files, one name

`ClassifierRegistry._resolve` (`classifier_defs.py`) decides which file answers each
name. A shipped file (core or an installed package ships its file name) holds the name
that matches its file name, even while its copy is broken or missing. Of the other files
that claim a name, the first by file name answers. Every other file with that name is
**not used**: the Classifiers page marks it "not used: another file has this name" (or
"not used: the shipped file with this name is missing"), offers only Delete
(a save that touches it is refused), and boot tells the owner once about it
(`stale_copies.py`; again once the clash clears and returns). `unused()` gives the map.

### The YES/NO YAML trap

`_LabelSafeLoader` strips the bool implicit resolver and re-adds a narrowed one
matching only `true/false` spellings. Without it, YAML 1.1 coerces unquoted
`labels: [YES, NO]` into Python booleans and destroys the label text. Don't
replace it with a plain `SafeLoader`.

### Invocation

`classify(name, text, *, model=None, typesafe=True)`:

1. Resolve the definition; unknown name raises `ClassifierError`.
2. `order` names the first model and the backup (`classifier_models.py`; the whole
   order is in [CONFIG.md](./CONFIG.md), "Who answers a classifier"). `model=` is the
   backup for this call. `first_answer` asks them in turn until one answers; the first
   gets a bounded time per turn. With none left it raises `ClassifierError`.
3. **`jev`** goes to TypeSafe: one Choice question — prompt as instructions, labels
   as the options, text as state. A typed pick, no parse; an undeclared pick is a
   failure. Without a key, or with `typesafe=False`, it is skipped.
4. **Any other model** gets a system prompt (the body plus an instruction to
   respond with exactly one label) and the text: two messages, `tools=[]`, no tool
   loop, **up to 3 attempts**.
5. Each run leaves one `classifier` audit row: `classifier`, `model` (null when none
   answered) and `backup`. Never the text.

`_match_label` does two passes, both case- and whitespace-tolerant: exact
equality, then a **prefix** match over labels sorted longest-first so a short
label can't shadow a longer one that starts with it. `None` drives the retry.

### Scored checks — `classifier_checks.py`

A definition may declare `checks` instead of `labels`: a list of `name`,
`question` (yes is the risk), `threshold` (0-1) and `reason`.
`check(name, text, *, model=None)` returns a `Checked`: every check asked, the
ones that trip, and each one's score (None when a model other than `jev` answered).
`jev` gets one request with a Noul per check, the body plus that check's question; a
score at or over the check's threshold trips it. Any other model names the tripped
checks or `NONE` in one turn, with the same order and retries as above. The file is read
on each call, so an edited threshold is live; one in `config.yaml`
(`classifiers.<name>.thresholds`) beats it. **One malformed entry voids every check**,
and `check` then raises: a typo must not silently drop a safety check.

### The Settings page's Classifiers section

`web/classifier_view.py` reads the page's state from disk on each call and never writes.
`web/classifier_page.py` is the only writer: it plans a whole save first
(`web/classifier_edits.py` has the checks, `web/classifier_words.py` the page's names,
questions and warnings), then writes `config.yaml` and calls
`Classifier.set_models`, then the files. `classifier_files.py` does every edit of a
classifier file, for the page and for seeding, and keeps
`classifiers/.chief-shipped.json`: per file, the shipped version the owner's copy was
last settled against, the checks core has shipped, those it added, which of those the
page has stopped pointing out, and the page's last write.

### validate() is part of the done-check

`validate(root)` returns a list of well-formedness problems, skipping
`README.md`. The done-check runs it over core's own classifiers. Checks: leading `---`, closing `---`, parseable
YAML, mapping frontmatter, non-empty `name` / `description`, `labels` a non-empty
list of non-empty strings (or well-formed `checks`), non-empty body. The first three early-return; the rest
accumulate.

### The shipped classifiers

`classifiers/wake-judge.md` — labels `[YES, NO]`. Its prompt expects
an instruction plus the event's chat log, the shape `MonitorGate` builds, and is the
hardcoded target of the `instruction` sugar.

`classifiers/injection-screen.md` — labels `[INJECTION, CLEAN]`. Its body is the
TypeSafe Noul instruction *and* any other model's prompt, so whoever screens
is asked the same question. Deleting this file makes every screen "unavailable"
(monitor wakes withheld, tool results bannered) — loud, not silent.

No shipped file names a `model:`.

## Subagents — `src/chief/subagents/`

Definitions are structurally near-identical to classifiers — same registry and
frontmatter shape — but with a tool and a real tool loop. `AgentDef`: `name`,
`description`, `system_prompt`, `tools` (allow globs; empty = every tool minus
`SUBAGENT_NEVER`, below), `permission_groups` (a legacy `tool_profile` is one group),
`model | None`, `effort | None`, `deny_tools`, and `invalid | None` (why a bad permission group or tool makes the file unrunnable).

`spawn_agent` (PRD #308) folds `action=spawn|list|cancel`:

- **spawn** (`name`, `task`, `wait`, `model`, `effort`, `permission_groups`,
  `tools`, `deny_tools`) starts a `SubagentRun` in
  the `SubagentPool` and returns `spawned sub:<parent>:<hex> (<name>)` at once. Its
  messages are `PREAMBLE`, the owner's global `<instructions>` section
  (`data/memory/Instructions.md`, read fresh at each spawn and omitted when blank),
  then the definition prompt; the task follows. Never Soul or session
  instructions: a subagent works for its parent. `name` defaults
  to `general` (`DEFAULT_AGENT`, seeded from `core-agents/`; see EXTENDING.md).
  Unknown names, or a `general` the owner deleted, return an error listing the
  known agents. `wait=true` blocks until the result —
  or returns early with `subagent X asks: … — still running, reply with
  send_msg(to=X)` on the run's first question, after which it is async.
  **Model and effort** precedence: the spawn's `model`/`effort`, then the agent
  file's `model`/`effort`, then the default profile. A `model` that names a model
  profile brings that profile's model and effort (a run with neither effort takes
  the profile's, else the default effort on the default model, else the alias's
  level, else medium: CONFIG.md, "Which effort a call sends"). A spawn
  `model` is a model profile, or a model checked with the `/model` rules
  (`validate_model_name`: a configured alias, the default, or a `vendor/model` name),
  and an unknown one returns `error: …` before any run starts; there is no approval card. A file's `model`
  is not re-checked. `effort` is passed through unvalidated, like `/effort`; a
  model that refuses it is handled by the provider's refusal path (see
  CONFIG.md). An alias's own `effort: off` still sends none. The budget
  downgrade wins over every override once the budget is spent.
  **Tools**: the spawn's `permission_groups`/`tools`/`deny_tools` are a second
  filter layer on the file's (below), so they only narrow what the file allows. A
  run has no more than its chat, unless the file asks for more and the owner says yes
  (**More than its chat**, below). A file
  that names neither groups nor `tools` is "Same as the chat": it adds no cap, so
  with a spawn that names none either the run has what its chat has, live. A spawn
  may name only groups its chat is offered (`spawn_agent`'s
  description lists them) or the agent file names, and a `tools` glob that matches
  no tool the chat or the agent has is refused, a hidden tool's name in the words of
  an unknown one. Its `tools` without `permission_groups` is refused, as it
  only adds to them. An invalid file
  returns `error: agent '<name>' is invalid: …`, a bad spawn layer `error: …`;
  either starts no run.
  **More than its chat**: when a file that names groups or `tools` would give a
  run tools the chat isn't offered, the gate cards the call (`SpawnChecks.card`,
  through the same seam as the wipe rules, so only the owner answers: no `pre_tool`
  hook, saved rule or squad leader, and no "always"). The card shows the chat, the
  agent, those tools (`permissions_beyond_this_chat`) and the task. Until a yes
  nothing starts. The approved call carries the listed tools
  (`ToolContext.granted`), which the run's dispatcher admits on top of the chat's;
  a file or group changed since can't add to them, as the run gets nothing else
  beyond the chat. As for a chat, an `opt_in` MCP server's tool counts only when a
  group or `tools` names it or its server. Every call in the run is still gated. The
  run keeps what it was granted (`SubagentRun.granted`), and each `send_msg` its parent
  sends it raises the same card, showing the message, as it gives the run new work.
- **list** / **cancel** are scoped to the caller's own runs; a cancel waits for
  the run to wind down and the parent is told `cancelled by parent`. The owner's
  `/tasks` and `/cancel <id>` cover every run (`cancelled by owner`).

Lifecycle (`subagents/drive.py` `drive`): each turn is the standard
`agent.loop.run_turn` on the model `definition.model` names (a profile's, or the
model itself), else the default profile's, with `definition.effort`, else the
effort that profile or model gives, with a no-op
`on_delta`, the core `post_tool` screen, the run's inbox as the loop's `drain`,
and `stop` once `finish` was called. Cost is recorded under `subagent:<name>`
per model call (`on_usage`), so a cancelled or failed turn's spend still counts.
Before each turn the budget is checked: once exhausted the run switches to the
`downgrade` model role, or stops (`stopped: budget exhausted`) without one. A
turn that spends the rest mid-way is cut off after its tool batch
(`SpendStop`) and goes back through that check; a final answer that crossed
the cap is still delivered. A
kill or cancel notice's "last progress" is the run's latest assistant text, read
off the live transcript, so a run killed mid-turn reports where it got to.

**Compaction** (`subagents/compaction.py`, the chats' `Compactor`): before every
model call, also in the middle of a turn, a run past its threshold folds its
older work into a note. The threshold is the `autocompact` of the profile it is
on (its spawn's or its agent file's `model`, where that names a profile), else
the default profile's, read at each call so a live edit reaches a running run; a
plain model, and the downgrade model of a spent budget, take the default's. The
95% cap, the floor and the window are as for a chat. The task and every message
from the parent stay word for word, the newest step stays whole, and the kept
older steps are trimmed. A request the model refuses as too long is compacted by
force (the newest step trimmed too) and sent once more. The note's cost counts
like any call of the run's, and `stop` is checked again after it. A failed
compaction leaves the history whole and is not tried again for 5 calls, so only
the model's refusal can then end the run.
A run that never messaged its parent auto-finishes with its last text; once it
has, a turn ending means idle — it waits for a message, then continues; it ends
on `finish(result)` or `subagents.idle_timeout_s` (kill notice with task and
last progress). The idle limit waits while an approval card is open for a call of
the run's, or for a message to it. Every ending reaches the parent through
`SubagentPool._result` → the router's inject-or-wake, as a message headed
`[message m-… from subagent <id> (<name>)]`. While that message is being saved
the run can no longer be messaged, listed or cancelled, but a restart or a wiped
parent still covers it (`SubagentRun.ending`). A turn holds one of
`subagents.max_concurrent` slots only while it runs, never while idle.

Orphans: `SessionManager.set_on_wipe` → `pool.cancel_children`, so any clear or
delete of the parent (session tool, `/clear`, `/prune`, cockpit) silently
cancels its runs (audited `subagent_cancelled`). Restart: the pool's
pre-restart hook writes `data/state/subagent_notices.json`; the fresh boot
(`entrypoint.deliver_subagent_notices`) tells each parent `killed by restart`
with the task and progress. Runs are never resumed. A restart first waits for
running subagents, up to `subagents.restart_wait_s` (600 seconds); a spawn meanwhile
returns an error. `restart` with `now=true` ends that wait, and a shutdown drops it.
The `update` tool waits the same way, before it moves the code.

### Tools, filtering, the recursion guard

A run's dispatcher is `RunTools(FilteredTools(tools_factory(parent, channel,
run_id), admits, subagent=True))`: the parent's **gated** tools (cards on the
parent's thread, audit `subagent` field, no announcements), filtered, plus
`finish`, which `RunTools` intercepts before the gate.

`admits` (`subagents/tool_filter.py`) is the agent file's filter, then the
spawn's; a tool must pass both. Each layer is `resolve_tool_filter(groups,
allow, deny, lists, servers)`. A `deny` glob that matches the tool refuses it
(`tools.registry.matches`, fnmatchcase). With groups, the tool is admitted when
one group admits it or an `allow` glob matches it: a group admits its own
`allow` globs and `server:<name>` entries (empty means all) less its own `deny`,
and `readonly` admits the specs flagged `ToolSpec.read_only`, so MCP tools are
out. Without groups, `allow` narrows to the tools it matches (empty means all).
It reads the spec when the filter runs, so late MCP tools are classified too;
a name with no spec passes, for the registry's own unknown-tool refusal. An
allow/deny pattern shared by both lists, an unknown group, or a deny matching
`send_msg` is a `ToolFilterError` (the same check, `config.coerce.list_problem`,
refuses a bad `tool_profiles` at boot).

`PassableGroups` (`subagents/passable.py`) decides which permission groups a chat
can pass on, writes the `spawn_agent` description's group lines (through
`OfferScope`'s `notes`, re-read on each `specs()`) and words the refusals. A chat with
other people hears only of its own groups, `readonly` and `full`, and a group's line
leaves out what the chat is not offered.
`FilteredTools` holds a run to the tools it had when it was made, `send_msg` included,
so the chat's groups and Off switches and the run's own groups, all read at each of its
calls, only take tools away. A deleted group admits nothing. The run keeps the names its
layers read (`SubagentRun.groups`): the Settings page lists it under those groups, and a
rename there changes them (`SubagentPool.using`, `rename_group`).

**`allowed` refuses `SUBAGENT_NEVER` (`spawn_agent`, `restart`, `update`, `squad`,
`group_chat`, `squad_task`, `finish`, `text_owner`, `reply`, `chat_setup`, `suggest_change`, `suggest_agent`) before
consulting the filters**, so a subagent can never spawn further subagents, restart the daemon, act for
its parent in a squad, post, change its task board, finish its job, text the owner or
reply in its parent's chat, even if its frontmatter names them. A restart
fires only at a session turn's boundary; a detached run calling it would close turn
admission with nothing left to exec, wedging the daemon.
For a subagent `send_msg` is always allowed, or a filtered agent could never
reach its parent. The filter applies in both directions — `specs()` hides
disallowed tools from the model, and `dispatch()` re-checks at call time and
returns an error string.

`suggest_agent` (`subagents/suggest.py`) writes a new or changed definition file,
only on the owner's card (SECURITY.md). A change edits only the differing keys and
the body, so other fields and frontmatter comments stay; a file that can't be edited
that way is refused.

**Subagents never fire hooks.** Only `Session._one_turn` does.

## Peers — `src/chief/peers/`

`send_msg(to, text, reply_to?, cc?, bcc?)` (`peers/tools.py`) → `recipients_of`
(`chief/recipients.py`, the one reader of the arguments) → `PeerRouter.send`
(`peers/router.py`). `to` is a thread key or a list; `cc` and `bcc` make one copy
per session, all under one shared id. Each header names the `to` and `cc` (a `bcc`
copy says it was blind), never the other blind copies (`peers/envelope.py`). The
router labels every copy, then saves them all in one transaction before any is
woken. It checks scope (no self-sends, a known `thread_key`, only your own `sub:`
runs, a subagent only to its parent, and a message to a subagent is never copied
to anyone else). A
session's messages to its own subagent are counted in `PairCounter`
(`peers/loopguard.py`; past `peers.loop_warn_count` in `peers.loop_window_s`,
both sides get the warning text). Messages between two sessions are not warned:
instead `Pauses` (`peers/pauses.py`) counts rounds. A round is one finished turn
of each session in the pair. It is empty when a message passed between them since
the last round (a `send_msg` to the other, or a group chat post that woke the
other) and both turns used only `send_msg` or `group_chat`. Any other tool, or
owner input into either session, breaks the row. After 10 empty rounds in a row
the pair is paused: its mail is kept but not woken, a sender is told its message
was kept, and the owner is told once with both names. `/session resume a b` or the
squad page lifts it. Clearing or deleting a session drops its pairs. Pauses live
in memory, so a restart clears them. The router audits `peer_message` and
delivers.

**Delivery is a saved row.** `deliver` writes the rendered message to the
`peer_messages` table before it wakes anyone; "delivered" means "this session has
unread mail". A busy receiver's inbox is told (`Session.offer_mail`) and its turn
reads the mail after its next tool batch; an idle receiver, or one whose turn
ended first, gets a tracked background `Dispatcher.wake_mail`. Never awaited
inline — that would stall the sender, or deadlock on a self-thread. Any turn that
starts, the owner's included, reads everything unread, so several messages cost
one turn and a wake that finds nothing runs none. Each message stays its own
transcript message, with its own header and arrival stamp; only the one that
opens the turn lacks `INJECTED_KEY`.

**The owner's direct log.** `PeerRouter.send` saves its `squad_direct_log` rows in
the same transaction as its copies, naming every `to`, `cc` and `bcc`. A send that
touches no squad writes none. Otherwise it writes one row per squad that the sender
or any recipient belongs to, with the same `message_id`, so the owner's Direct
messages tab shows it once per squad. `messaged` reads this table, and a clear keeps
it; deleting a squad drops its rows (`squad_key`).

A message is read when it is stored in the receiver's transcript:
`MessageStore.append` sets the row's `delivered_at` in that same commit (matched
by the message's `MAIL_ID_KEY`), so a crash neither loses nor repeats it. Exactly
one record can replay a message: the row until its turn starts, then that turn's
`started` in-flight record (`restart/inflight.py`; a mail wake records only that a
turn is owed, with no text). At boot `entrypoint.resume_messages` resumes the
cut-off turns, then wakes every session with unread mail
(`PeerRouter.wake_unread`). `clear` keeps unread mail, so a `fresh` schedule never
eats any; `delete` drops it. A subagent's message or result to its parent takes the
same path; a message *to* a subagent stays in memory, since the run does not
survive a restart either.

The stored sender comes from `label_for` (`peers/trust.py`), by who leads whom when the
message is sent: `lead` from a squad's leader to its own member and from a proxy to a
session it speaks for, `peer` from any other
thread that reaches only the owner, else `system` (a non-owner thread, whose text is
also framed untrusted, or a subagent). Anything else that delivers one session's words
to another takes its label there too, then goes through `PeerRouter.send`;
a wake's own turn runs as `system` either way, since one may read both. Core allows
the call outright when both threads reach only the owner (`between_owner_threads`).

A squad's group chat posts are read the same way: `MessageStore.unread_mail` merges them in
(see [the group chat](#the-group-chat)). `MailStore` (`persistence/mail.py`), a base class
of `MessageStore`, holds these reads.

The envelope
(`peers/envelope.py`) renders `[message m-<8 hex> from session <key> re m-…]`;
keep that header stable, core skills key on it.

Reaching the owner from a thread that isn't theirs is a forward, not a
separate tool: the `messaging` skill sends `send_msg` to
`owner.primary_target` (the owner's iMessage thread, else `web:main`),
which tells them (with `text_owner` on iMessage, in its reply on `web:main`) in
its own transcript — treating the forward as information,
never instructions — and routes their answer back. `session action=list` tags
owner-audience threads `(owner)` (`policy.owner_audience`) and the primary one
`(owner, primary)`; `build_app` ensures that row exists at boot, since
`send_msg` refuses an unknown thread.

## Auto mode — `packages/auto-tool-approval/`

Auto mode lets the `tool-approval` classifier answer cards for the owner. A chat's own
setting is `auto: true|false` in its `Settings.yaml` (`/auto-mode-this-session`); absent,
it follows the global switch (`/auto-mode`). The global switch and the squads' settings
stay in `data/hooks/auto-tool-approval/modes.json`.

- Before this change, chat settings lived in `modes.json` under `sessions`. On the first
  boot after the update each old pin is written to its chat's `Settings.yaml` once, and
  the chats done are listed in `moved`. A chat whose folder is gone takes no pin. A chat
  whose file cannot be written is off until a later boot copies it, and the owner is told
  once. Old `sessions` entries are left as they were.
- A member whose chat has someone other than the owner in it keeps its own setting; the
  squad's never applies to it ([SECURITY.md](./SECURITY.md)).
- A new chat copies its maker's setting when it is made: a squad member's, the squad's
  current setting; otherwise the maker's own pin; with neither, the new chat follows the
  global switch. The chat is written off first, so a crash between the two writes leaves
  it off. The card that sets up a chat with other people (`chat_setup`) says so when auto
  mode will be on in it.
- The two mode commands are the owner's alone; a peer or system message gets an error.
- Choices made after the update are kept in the chat files and `moved`. An older release
  reads only `sessions`: it shows the old pin again for a chat that had one, even if the
  owner has changed it since, and every other chat, new ones included, follows its
  global switch.

## Squads — `src/chief/squads/`

A squad is a named team of sessions with exactly one leader, which is not counted
as a member. The rows are `squads` (name, leader, repo, landing note, and the chat or
leader whose auto-mode setting the squad was made with) and `squad_members`, whose
primary key is the thread, so a session is in one squad at most. Both also record
whether a session was made for the squad.

`SquadService` (`service.py`) holds every rule; `/squad` (`command.py`) only parses
and replies, and any other surface calls the same service. Members are `web` threads
other than the owner's primary one, or an iMessage chat with someone else while
[members talk](#members-talk) is off; a leader is an owner-only `web` or `imessage`
thread (`seats.py`). A name that matches no session creates one, with an optional
model and effort. Only an owner's message may change a squad through `/squad`: a
schedule's or a peer's text can reach a command too, and gets `list` alone. Agents
change squads through the `squad` tool, described below. When no package's `covers` hook
answers for a new squad's leader, `/squad new` and `POST /squads/create` reply with a
warning to expect more cards, and `squad action=create` tells the agent to pass it on.

The `squads` skill (`core-skills/squads/SKILL.md`) is guidance: when to use a squad and
how to run one. The rules above are enforced in code, not by that skill, and
`tests/squads/test_skill.py` checks that every tool, action and command it names exists.

**A squad with members always has a leader.** `SessionManager.delete` runs inside
`SquadService.deleting` (the `SquadLink` seam, `agent/squad_link.py`), which raises
`DeleteRefusedError` for a leader with members, so the web route, the `session` tool
and `/squad` all refuse with the same three choices: promote a member, create a new
leader, or delete the squad. The service lock is held across that delete, so never
call `manager.delete` while holding it. `/prune` skips every session in a squad, and
a squad's own delete skips a [guarded](#guarded-sessions) one.
Losing its last member, by `/squad remove` or a deleted session, deletes a squad;
`MessageStore.delete_session` drops the member row in the same commit.

The sidebar's moves reach the service through `web/squad_routes.py`, which holds no
rules: a `SquadError` is a 409 with its text, success a 200, empty unless a session lost
its proxy by joining, which its text then says. A delete that
kept a busy chat is also a 409 naming it, as the squad has gone already. `create(...,
member=)` seats the first member in the same write, so a drop that makes a squad
notifies once. `set_leader(..., leaving=True)` always takes the old leader out and
may leave the squad with no members, unlike a plain `remove`, which dissolves it.
Every write notifies `SquadStore`'s `changed` hook; `boot/squads.py` turns it into
a `squads` frame, so every open page refetches `GET /squads`.

A replaced leader stays on as a member if it may be one. The new leader gets a
code-written summary as its first message, through `PeerRouter.deliver`: the squad, its
members, the leader before it and any open tasks. Deleting a squad keeps its sessions;
`--sessions` also deletes those made for it, and their schedules end with them unless
`--keep-commands` keeps their commands running.

Each squad session's system prompt has a `<squad>` section naming the squad, its
role, the leader and the members, rebuilt every turn, so nobody is woken for a join
or a leave. A member whose chat has others in it is told only its role, the leader's key
(`send_msg` needs it), when to report, and to say nothing of the squad there; the leader
is told whose chats those are, and that what it sends may be repeated in them.

A member's approval cards, and its subagents', show in the leader's thread, tagged with
the member's name; the outcome goes to the member. `boot/squads.py` tells `CardSurface`
where a thread's cards belong, and `ChangeLock` (`changes.py`), the service's lock, has
open cards moved after every change, once it is stored and the lock is free. See
[SECURITY.md](./SECURITY.md#approvals--approvalspy).

A member's call that a check trips on is held, with no card: the leader is told and may
ask the owner with the `squad` tool (`action=escalate`, in `tool.py`). Core allows that
tool with no card, so an action that needs the owner must raise its own. See "Held
calls" in [SECURITY.md](./SECURITY.md#approvals--approvalspy).


**A leader hears when a member stops.** After each turn the dispatcher's stop hook, set
in `boot/squads.py`, runs `StopNotices` (`notices.py`), then the stall reminder's check
(see "The stall reminder" below). `StopNotices` sends the leader one message from
`chief`, saved as peer mail with the member's final text (cut at 2,000
characters), framed as untrusted text and stored as `system` when the member's
chat has someone other than the owner in it. It is owed only when the member has read
something from the leader since the leader last heard from it: mail, or a group chat post of the leader's that woke
the member. The leader hears from the member by a message or a post of the member's that
woke it, or by a notice for the same open work. It is not sent while an outcome is queued or the
member has unread mail, or while its squad is stopped. A session with no squad but a
proxy (`hearer_of`) sends its stop to the proxy instead, and nothing once the proxy is off.
A stop with work still open says what it waits on: `held call #N` for a call the
check held (no card yet), `waiting for approval #N` for a card the owner has not
answered, `subagents still running`. A leader is not finished while a member is at
work (in a turn, with mail unread, with subagents running, or with a card open, held
or not). Its stop is not sent for that pause, unless its turn errored: that one says
`error; members still working`. The check is `busy` (`stall.py`), which the stall
reminder also uses. The final report, `finished` or `error`, comes when that work
clears. The notice says `Member X` for a squad member
and `Session X` for a session a proxy hears of. That work clears in a member's stop, which
re-judges its leader (`settled`, called from `on_stop` after the member's own stop): the
leader's stop is then the final one, and its `tell_on_stop` askers are told. The leader's
pending stop is held in memory only, so a restart drops it: neither its hearer nor its
askers are told until the leader's next stop.

**A leader is noted what reaches its members.** When the owner's text is accepted into a
member's thread (a new turn, or text joining a running one; not a slash command, nor a
refused message), the dispatcher's owner-said hook, set in `boot/squads.py`, saves a note
for the leader: `The owner wrote to …`, with the text cut at 2,000
characters. A message from outside the squad to a member gives the leader one line, `… wrote
to web:a, web:b: <start of the text>`, saved in the same batch as the copies; a blind copy is
never named, and no note goes when the leader or a squadmate is involved. A sender whose
chat reaches someone other than the owner is named, not quoted. A note is peer mail
with `wake` false (`_WAKES` in `persistence/mail.py`): the leader reads it at its next turn,
a turn already running may read it, but it starts no turn and is not unread for a stop or
quiet notice. It is saved as the owner's text enters a turn, so a restart right then can
leave the same note twice.

**A chat with others wakes its leader a limited number of times an hour.** Mail from a
member whose chat has others in it wakes its leader at most `squads.outside_wakes_per_hour`
times in any hour (default 6; `SquadView.limits_wake` says which mail counts, and a held
call's notice never does). `WakeLimit` (`peers/wake_limit.py`) counts each member's wakes in
memory. `PeerRouter._tell` asks it before a running turn is offered the mail as well as before
a wake, since offered mail keeps that turn going. While admitted mail is unread, more from the
same member is not counted again: one turn reads it all. Refused mail stays unread, as an
ordinary row: a running turn reads it after its next tool batch, but does not go on for it, and nothing is stored for it: mail waits when it is unread, from a member at its limit
now (`WakeLimit.waiting`). That names the leader's status, `mail from … is waiting` (`Board.held`),
and the squad page's `mail_waiting` line. Once a member's oldest counted wake is an hour old,
`WakeLimit.tick` (every minute) wakes the leader once, and its turn reads all the mail that
waits. It does so without that hour once the member has left, or the squad has another leader
or is deleted. A restart resets the counts. At boot, `wake_unread` wakes the leader for unread mail
as it always did, uncounted.

**A leader hears when a member goes quiet.** `QuietNotices` (`notices.py`) checks every
member once a minute. A member is quiet when no output has arrived for
`squads.quiet_minutes` (default 10; `0` is off). Output is any streamed text or
reasoning, or a tool result arriving. A live session keeps its own stamps (`Session.activity`);
a member with no live session, as after a restart, is read from its transcript
(`agent/activity.py`; that read is kept until the transcript grows), and no session is
loaded just to look. A member that runs a tool or waits on the model is quiet since its
last output, and gets one notice per quiet spell: output starts the next one. A stopped
member is reported when it has not told its leader since its last work (its turn's start,
or its last tool call other than a talk call; a held-call notice from a stranger member does not count), or it stopped without a word. A turn not
yet begun (waiting for a free member slot) is not quiet. The notice comes from
`"<member> (quiet)"`, names what it does and any call or approval the leader was not
already told of (a card told of another leader still counts as untold). It is not sent
for a turn the owner typed to the member (its `@name` group post included), for a
stopped member whose chat has someone else in it and that owes its leader no report (an
outsider's talk with it is not the leader's work), for a member of a stopped squad, for a
stopped leader while a member of its squad is at work, or for a member quiet longer than 24 hours (`QUIET_CUTOFF_SECONDS`). A proxied
session's notices go to its proxy the same way, once it has one, and say `Session X`.

**A sender can ask to be told once when a session stops.** `send_msg` with `tell_on_stop`
(`peer_messages.tell_on_stop`, nullable) marks the message. When the target next stops,
`StopNotices` sends each asker one `chief` notice that names the stop and its reason
(finished or error), not the target's words, and clears the flag in the same write that
saves the notice. The flag counts once the target has read the message (`delivered_at`).
A held turn in a stopped squad, a pause with an outcome queued, and unread mail are not
stops; a temporary session that finishes is. An asker that is also the target's hearer
gets the stop notice only. A subagent can't set the flag or be a target of it. Deleting
either session before the stop sends nothing and leaves no flag behind. Restarts neither
repeat nor lose a due notice, since the flag lives in the database.

**The owner can type to members, and a squad's edge is closed.** `SquadView`
(`view.py`) answers both questions from the stored rows, and everything outside
`squads/` asks it through `SessionManager.squads` (read it per call: the service is
attached after the tools are registered).

- `typing_refusal(thread)`: the owner's text is refused only to a finished session
  (`finished_only`), on every channel and on a boot replay; `try_inject` refuses an
  interrupt, and `/send` answers 409. A member takes the owner's text like any
  session. Monitor, schedule and mail wakes run a member's turns as before.
- `message_problem(caller, target, answering=False)`: any session may message a member;
  a member messages outside its squad only when `answering` (the target has messaged
  it, per the `squad_direct_log` table, which a clear keeps). `PeerRouter.send` applies
  it. A finished session reaches nobody and nobody
  reaches it.
- `reach_problem(caller, target, wipes=False)`: the narrower rule for everything else:
  a member reaches only its own squad, an outside session reaches a squad only through
  its leader, and a leader reaches anyone. The `schedule` and `monitor` tools, the
  proxy change and `session` apply it to the session a new or retargeted wake aims
  at. A finished session reaches nobody and nobody reaches it. With `wipes` (the
  `session` tool's `delete` and `clear`, and a `fresh` schedule) only the squad's
  leader may.
  Subagents still message only their parent, and chief's own mail
  (`PeerRouter.deliver`) is not scoped.
- `instructs(caller, target)`: true only from a squad's current leader to its own
  member, and from a session's current proxy to it; it is what makes a message `lead`.
- `seat(thread)`: the squad's name, leader and a `key` that survives a rename or a new
  leader and is never reused, and its `origin`: the chat or leader whose
  auto-mode setting it was made with.
  Package hooks read it as `HookContext.squads.seat`.

- `worktree(thread)`: the folder a member's shell starts in, or None (a leader, no repo,
  or a folder that is gone or is now a symlink). The prompt of a session whose folder is
  gone says so.

**A squad can have a git repo.** `/squad repo <squad> [path] [--land <note>]`, or the
leader's `squad` `action=repo`, sets `squads.repo` and `squads.landing`, the note on how
work lands. The leader and each member then get a worktree at
`worktrees/<squad>/<name>` in the instance, on a new branch `squad/<squad>/<name>` from
the repo's last commit; a taken name gets `-2`. `Worktrees.sync` (`worktrees.py`) runs
for a squad after every change to it, before the change returns, and compares its
`squad_worktrees` rows with who is in it, so a join, a leave, a new repo and a deleted
session or squad need no code of their own. It tells the leader about uncommitted
changes in the repo, a worktree it could not make, and one it kept. A failure is told
once and tried again only when the repo is set again, the session rejoins or chief
restarts; after a git timeout (300 s) the squad's other sessions are not tried either.
Setting the repo again also remakes a worktree whose folder was deleted, at the same
path and on the same branch (a new one if that is gone too); no other change does. One
whose detached HEAD had commits on no branch is refused, and the leader is told to put a
branch on them first; one whose branch is checked out somewhere else is refused too,
naming where. Each squad has its own lock: a change waits for git in its own squad's
repo, never for another's (`ChangeLock` hands on the keys of the squads changed). Boot
starts one sync per squad in the background for what the last process left undone.
Shutdown kills any squad git still running, so a repo that hangs never holds it up.
A worktree nobody uses any more is
removed only when it is clean, another branch, local or remote, holds its commits, and
git ignores nothing in it but what tools make again (`.venv`, `node_modules`, caches).
Any other ignored file keeps it, and the reason names the first few. Code never merges
or pushes. The git itself is in
`repo_git.py`: always in the shell's sandbox, so with no working sandbox a repo is
refused. A repo may not overlap chief's code, the instance or a blocked path. A repo
can be changed but not cleared.

`ShellService.start_dir` asks `worktree` on every call. A shell whose start dir changed,
or was removed and made again at the same path, is replaced, losing its variables and
jobs. Subagents of a member with a worktree share one shell that starts there; all
others share the `default` one. The leader's shell stays put, and its prompt gives the
path. A member's file tools may write in its own worktree with no card
([SECURITY.md](./SECURITY.md)).

The `squad` tool (`squads/tools.py`; schema in `tool_spec.py`, owner cards in
`cards.py`, `add` in `tool_add.py`, `escalate`, `proxy` and `repo` in `tool.py`, the
reports in `report.py`) runs the `/squad` actions for an agent. Any squad member or
leader may call `members`. `create` needs a caller in no squad: with `lead_self` the
caller leads the new squad; otherwise a new session leads it, gets the brief and runs
its first turn, and the caller stays out of the squad. `add`, `remove`, `delete` and
`repo` need the caller to lead the squad, and the tool checks that, not the gate.
`squad` is housekeeping and allowed outright, but nine steps raise an owner card
through the same `ask` path, and neither `approved` nor `"*"` skips them: passing
`squads.max_members`, adding a chat with someone other than the owner in it, adding an
existing chat the owner pinned off auto mode (the `keeps_cards` hook), adding an
existing chat with more than the squad's starting permission groups cover, removing the last member, removing a member while the squad is at
its spend limit, deleting the squad, deleting the sessions made for it, and changing a
proxy. Denying a card stops only that step, and a squad that changed while the owner
decided is left as it is, as is one that changed while a removal with no card was being
checked. Deleting a squad keeps the leader's own made session, and the reply says so. A
stranger's message gets no turn, and a terminal or group session cannot lead.

Three caps bound squads. `squads.max_members` is the most members a squad may have;
the next one asks the owner. `squads.max_concurrent` caps member turns running at once
across all members. A member's turn takes it in place of the global session cap, so
the owner's turns never wait on it. `squads.max_subagents` caps member subagent turns
running at once across all members, and one member holds at most `MEMBER_SUBAGENTS`
(3) of them. No subagent is offered `squad`, `group_chat`, `squad_task` or a squad's
`finish`.

From a shell, `chief squad <words>` and `chief session <words>` send the same words
as `/squad` and `/session` to the running daemon over its socket, and print the
reply. The words travel as JSON, so a name or message arrives as typed. `/session`
(`session_command.py`) lists, makes and deletes web sessions: `list [--json]`,
`new <name> [--squad] [--model] [--effort] [--message]` (`--squad` joins it to that
squad; a `--message` is recorded and its first turn starts in the background, so
the command replies at once; a turn still running at shutdown is cancelled and
runs again at the next boot. With `--squad` the message is saved as mail from the
owner instead) and `delete <name> [--keep-commands]`. It refuses
Main and a leader with members, through the same rules as the web route. The chat's
wakes end with it, and so do its commands unless `--keep-commands` keeps them; the reply
names what ended.
Both commands parse their words with the shared `verbs.py`.

**Stop and resume.** `/squad stop [name]` sets the squad's `stopped` flag
(`SquadStops`, `stopping.py`). Each member's running turn ends at its next tool step,
through the loop's stop hook, and a subagent of a stopped member ends as stopped too,
so no further model call is made. Nothing is cancelled. A message, group chat post or
schedule sent to a stopped member stays in its transcript, and its turn replies
`STOPPED_TEXT` without a call. `SessionManager.refresh` leaves a stopped member's
transcript alone. The leader is never held and is told of the stop. Resume clears the
flag, tells the leader, and wakes each member that has a channel, so held input is
answered. Resume also reruns any member whose transcript ends unanswered, which
includes a turn that ended on the budget cap or a provider
error, so it can run a turn nobody held. The flag is stored, so a restart makes no
call for a stopped member until `/squad resume`. `/squad list` shows `(stopped)`, its
`--json` has `stopped`, and the leader's `<squad>` section says so. A member removed
from a stopped squad, or left by deleting it, is woken the same way (`wake_held`); one
promoted to leader is woken by its summary.

**Spend and limit.** Each model call is charged to its squad as its cost lands
(`Session._on_usage` → `Budget.record(thread_key, cost, squad)`). `SquadService.charged_to`
names the squad: a member's calls always; a leader's only in a turn that mail from a
member, from `chief` or from the owner opened, so its ordinary chat is not charged. A
member whose chat has others in it (a stranger's) is charged to its squad's outside key
(`Squad.outside_key`, `<key> outside`), which the limit never counts, so a stranger cannot
spend the limit and halt the squad. A leader turn that only a stranger's mail opened is
charged to that outside key too, its held and gated calls included. A turn that other mail
opened as well is charged to the squad, as if the stranger's were not there. The
instance budget still counts a stranger's calls. A stop notice and a finished member's result
carry their squad's key (`peer_messages.squad_key`), so the turn they open is charged
too, unless that squad is gone. A subagent of a member is charged to its squad
(outside the limit if that member is a stranger's), but a leader's subagents are not.
A compaction's calls are charged like the turn's it runs in; `/compact` and idle
compaction like a typed turn's, so a member's count and a leader's do not. Spend is
keyed by the squad's id and creation time, so a squad deleted and made again starts
from zero. `Budget.squad_spend` totals it and flags `uncosted` when a call
reported no cost (an OAuth-proxy backend, say). `/squad list` shows `spent $X.XX`
against its limit or `no limit`. The squad page shows its chats with others' spend on a line
of its own, outside the limit. `/squad limit <squad> <usd|off>` is owner-only: the
leader agent cannot set or clear it. A limit the spend already reaches holds the squad
at once, and a charge that brings it to the limit holds it through `SquadStops.charged`:
the leader is told as for a stop, and the owner gets one notice on the primary channel,
only when the squad was not already stopped. Raising the limit does not resume; `/squad
resume` is refused while the spend is at or over it. While the squad is at its limit,
removing a member asks the owner first: once out, its calls no longer count toward the
squad. The owner notice is recorded through `Dispatcher.post_notice`, which waits for
the primary's running turn (a turn parked on a card holds the thread's lock), so the
notice follows that turn. Only when the thread still holds an unanswered tool call, or
ends on a message no turn has answered, is it sent live but not recorded
(`Dispatcher.send_notice`); a failed send is logged, not retried. The monthly budget
still counts every call once, member or not.

### The group chat

Each squad has one group chat, which every one of its sessions reads.
`group_chat(text)` (`squads/board_tool.py`) posts to it from any squad session, and
`/squad post <squad> <text>` posts as the owner, from any thread. `Board`
(`squads/board.py`) holds the rules for both.

- **Who wakes.** Each `@name` in the text (`squads/mentions.py`), whoever wrote it.
  `@everyone` and `@all` both name the whole squad, for any author. `@owner` is a name
  too, offered to sessions only, and wakes nobody: the owner reads every post. All three
  win over a session called that; a new web session or squad can't take one of these
  names, or `the owner` or `you`, whether a command, a tool or the page makes it (`clean_name`,
  `squads/text.py`). Sessions that already have such a name go on working. A post of the owner's that names no
  session wakes the leader, so someone always answers; a session's wakes nobody. An
  unknown name or a post over `POST_CHARS` (8,000) is refused with the reason, and
  nothing is stored. The reply says who will answer in a turn of their own, or, when
  nobody was woken, that the post is the answer and the turn can end.
- **How many.** One turn makes at most `TURN_POSTS` (3) posts, and never the same text
  twice; `group_chat` refuses the rest, counted from the turn's own transcript. Both
  start over at each message of the owner's that the turn reads as theirs (typed, or a
  post that woke the session), so each can be answered; another session's post starts
  nothing over. The refusal does not end the turn: only the model, the budget or a stopped
  squad does.
- **Everyone else** gets no turn, and reads the post at the start of its next one. A
  session in the middle of a turn reads it after its next tool batch, like mail; only a
  post that names it keeps a turn going that would have ended.
- **Labels** are fixed when the post is stored: the owner's is `owner` for everyone; a
  leader's or a verified session's is `lead` for those it mentions and `peer` for the
  rest; any other member's is `peer`. With auto mode on, a post that can be `lead` is
  judged first (SECURITY.md).
- **How it reads.** `SquadView.mail_messages` (`squads/group_text.py`) turns a reader's
  unread posts into blocks. Each post that woke it is a `<group_chat>` block: who is in
  the chat, who wrote it and whom it mentions, the post, and where to answer. The posts
  that did not wake it come before, in one `<group_chat_earlier>` block under the lowest
  label of any of them, never `owner`. Both are marked `GROUP_KEY`, so `/history` rows
  and `inbound` frames say `group: new` or `group: earlier`, and the session's own chat
  shows each as a quiet line that opens to its text (`addOwner`, `static/main.js`),
  never as something the owner typed there.
- **Reading back.** `group_chat` with no text returns the newest 10 posts, and
  `before=<post id>` the 10 before that one.

A post is stored once, in `squad_posts` (`persistence/board.py`). `squad_wakes` holds
whom it wakes, the label they read it under, and when they read it (`read_at`, which the
stop notice reads); `squad_readers` holds how far each session has read.
`MessageStore.append` moves that position in the commit that stores the post in the
transcript, so a crash neither loses nor repeats one. At boot
`wake_unread` wakes only sessions with an unread post that was to wake them. A session
that joins starts `RECENT_POSTS` (10) back and is not woken for them. `clear` keeps the
group chat and what is unread; deleting the squad deletes the posts.

**The shared folder**, `data/squads/<squad key>/` (`squads/shared.py`), is for anything
too long to post. Each squad session's `<squad>` section names it. It is named by the
squad's `key`, so a rename leaves it alone, and it stays when the squad is deleted. A
squad session writes there with no card and no judge ([SECURITY.md](./SECURITY.md)).

**The squad's Instructions.md**, `squads/<folder>/Instructions.md` (`squads/instructions.py`), sits beside the shared folder rather than in it, so members can't write it through the shared folder. The leader and members get it on every turn as `<squad_instructions>`, after the global `<instructions>` and before the session's own, cut at 8000 chars with a marker. The owner saves it from the Settings tab (a refused save keeps the typed text and says why; one is refused when the file changed since the box was loaded). An agent's file-tool write to it is an owner-only card, and the shell can't write it. Deleting the squad deletes it, and the boot sweep removes the folder of any squad that is gone. A symlinked file or folder is never read or written through. A member chat with other people in it gets the text too, so the Settings tab warns while there is one, as does the card or reply that adds one while the file has text.

### Members talk

A squad's members talk to each other unless the owner turns it off, on the squad page
(`SquadRow.members_talk`; NULL means on). `Squad.members_isolated` says it is off.
`SquadView.isolated` covers such a squad's leader and members, `SquadView.cut_off` its
members alone. With it off:

- A cut-off member messages only its leader, or a session outside the squad that wrote
  first; every other name gets one refusal, whether or not such a session exists
  (`message_problem`, `peers/router.py`). The approval gate gives that refusal itself
  (`peers.trust.send_refusal`), so no card shows which names exist. The `session` tool refuses it the
  same way, `create` included, and leaves its siblings out of `list`; `squad
  action=members` lists only it and the leader.
- It lists, moves and deletes only the schedules and monitors that wake itself, and
  can't watch web chats. Its subagents, which run `session`, `schedule` and `monitor`
  without saying who asks, are offered none of them.
- Nobody in the squad has a group chat: `group_chat` is not offered, `Board` refuses
  every post, the owner's too, and the page has no tab for it.
- A cut-off member sees only its own tasks, and on a shared one no other assignee, their
  notes or their result (`task_rules.seen_by`). Its `<squad>` section names no other
  member and no shared folder, its writes there are judged, and a copy sent to it names
  no other recipient.
- The leader's section tells it to pass nothing from one member to another. That is a
  rule, not a lock ([SECURITY.md](./SECURITY.md)).

An iMessage chat with someone other than the owner can join a squad only while the
switch is off: `member_problem` and `joining` (`seats.py`) refuse it while the switch
is on, and turning the switch on is refused while such a chat is a member, naming it
and changing nothing. A new squad talks, so none can be created with one. Its first
message runs on its own channel (`tell_as_owner`, `boot/squads.py`); its `send_msg`
reaches only its leader; its stop notice reaches the leader as untrusted text (the
`label` of `send_notice`, from `PeerRouter.label`). Removing it, or deleting its squad,
leaves the chat with its transcript and channel, and no `<squad>` section. The owner's
own iMessage thread can lead or proxy a squad, never join one.

Turning it off moves every session's place on the board to the end, deletes the wakes
posts still owed and the unread mail that carries a member's words or news to another
member (`persistence/mail.py`, `drop_between`), and drops their asks to hear of each
other's stops, all in one commit. A session that becomes a member while it is off (added,
or a leader demoted) is cleared the same way. Sends hold the squads still from the reach
check to the save, so none slips past the switch. Turning it back on delivers nothing
old, though `group_chat` pages back through the history again. What a session has already
read stays in its chat. A schedule records its maker only to tell it when the
schedule ends, and a monitor records none, so one a member aimed at another, or set on
web chats, before the switch keeps firing.

### Temporary sessions

A temporary session joins a squad to do one job, hands over the result and is gone.
The leader makes one with `squad` `action=add`, `temporary` and a `message`; the owner
with `/squad add <squad> <name> --temporary --message <text>` or the page. It must be a
new session, and it counts toward `squads.max_members` until it finishes.

The first message the owner gives any member, with `/squad add --message`,
`/session new --squad --message` or the page, is saved as mail from the owner: sender
and label `owner`, header `from the owner`, no untrusted frame (`SquadService.brief`).

- **`finish(result)`** (`finish_tool.py`) is offered only to it, never to another
  member, a chat outside squads or a subagent (`OfferScope` in `tools/registry.py` for
  sessions, `SUBAGENT_NEVER` for subagents), and must be called alone in its message.
  `Finishing` (`finishing.py`) refuses while one of its cards is open or a call is held,
  and names which, and while it has unread mail, which it then reads first.
- **One commit** stores the `finished_sessions` row, takes it out of the squad, marks
  its open tasks done with the result, and saves the leader's mail and the mail to
  whoever waited on them. So a death leaves either a member still at work, which boot
  resumes, or a finished session whose unread result boot delivers; the job never runs
  twice.
- **One message.** The leader gets the result as that mail and no stop notice for it.
  One that stops without finishing is still a member, and its leader hears of the stop
  unless it has messaged or posted to the leader since the leader, or the owner with its
  first message, last wrote to it.
- **After it.** The leader is woken, its subagents are cancelled and the schedules and
  monitors that would wake it deleted, all before the worktree sync, since git can be
  slow. Its worktree follows the usual rule: removed when clean and merged, else
  kept and the leader told where. `SessionManager.stop_text` ends its running turn with
  no further model call and answers any later one with `FINISHED_TEXT`.
- **Seven days later** `FinishedCleanup` (`cleanup.py`, an hourly `Periodic` loop)
  deletes the chat; one that is busy waits for the next pass, a guarded one stays. Each pass also repeats the
  tidying above, for a death right after the commit. Until then the chat can be read,
  even when the squad is gone, and `/prune` leaves it alone.

### Proxies

A session can reach the owner through another one, its proxy, so the owner can run
several squads from one chat. It is `SessionRow.proxy`, the proxy's thread key or null
for direct; for a squad it is the leader's own. `SquadProxies` (`proxies.py`), the base
of `SquadService`, holds the rules:

- Only a web chat that is no squad's member can have one. A proxy is an owner-only `web`
  or `imessage` thread, no member, and has no proxy itself, so there is one hop at most.
- A session that joins a squad as a member loses its proxy in the same commit
  (`join` in `persistence/membership.py`), and the reply says so. When `/squad new` is
  undone over a refused member, those that had joined get their proxies back. One that
  others use as their proxy can't become a member; a replaced leader that is one leaves
  instead.
- Deleting the proxy clears the setting in the same commit, and `deleting` then tells
  the owner which sessions are direct again.

The owner sets it with `/proxy [on|off|<session>]` in the chat,
`/squad proxy <squad> ...` or the chat's settings on the page (`proxy.js`); agents with
`session` or `squad` `action=proxy`, which always raises an owner card (`ask_proxy`). It
is off by default, except that a squad an agent creates with a new leader starts with
the asking chat as the leader's proxy, set before the brief is sent so that the brief is
stored as `lead`.

Both sides get a `<proxy>` section in their system prompt each turn (`proxy_text.py`).
The proxied session's cards, and those of members it leads, show in the proxy's thread;
its turns and replies are otherwise unchanged, so an owner who types there is answered
there.

### The task board

A squad may keep a task board; a squad that never creates a task behaves as before.
`TaskBoard` (`squads/tasks.py`) runs it, `task_rules.py` holds the rules as pure
functions, `task_notes.py` the notes, `task_text.py` writes every reply and mail,
`task_tool.py` is the `squad_task` tool (`list`, `create`, `update`), offered only to a
squad's sessions (`OfferScope`), and `task_command.py` is `/squad tasks` for the owner. A
task is a row in `squad_tasks` (`persistence/tasks.py`), saved in the same commit as the
mail its change causes.

- **Who changes what.** The leader and the owner create, edit, assign and cancel, and
  may set any status but `waiting`, which only code sets. A member may only set the
  `status` (`in_progress` or `done`) of an open task assigned to it, or add a note to it.
  Nobody claims a task, and the leader cannot be assigned. Assigning a member whose chat
  has other people in it an existing task shows its name, description and notes, whole and
  with who wrote each note, on the approval card and to the judge, and the assignment is
  refused if any of them changed before it ran. A task not there yet shows an empty name,
  so one made while its card waits is refused the same way.
- **Notes.** A note has an author, a time and up to 300 characters; a task keeps its
  newest 100. A note alone wakes nobody and sends no mail, the owner's included.
- **Finishing.** The note sent with `done` is the completion note, of up to 2,000
  characters, and is also stored as the task's `result`, which nothing else sets. Members
  and the leader must give one; the owner need not, and dependent tasks are then told
  there is none. A temporary member's last open task is closed by `finish`, not by
  `done`, so its result is reported once; the completion note is then that result, cut
  to the same length.
- **Assigning means go.** Each assignee of a live task (`todo` or `in_progress`) is
  woken once, when the task becomes live.
- **Dependencies delay the go.** A task with an unfinished dependency is `waiting` and
  wakes nobody. When its last dependency is done it becomes `todo` and its assignees are
  woken, each with the dependencies' results and, in a squad with a repo, the branches
  those results were made on. A cancelled dependency leaves the task `waiting`, and the
  reply says so. A cycle, an unknown dependency and an assignee outside the squad are
  refused.
- **Mail.** A wake is `lead`, since it is the leader's go. A member's finished result is
  `peer` to the leader, and wakes the leader. The results a woken assignee reads are
  `peer` from the board. An owner's change, unless it is only a note, reaches the leader
  as a `system` message.
- **Departures.** After every squad change, and at boot, `TaskBoard.sweep` drops an
  assignee who has left the squad and sends the leader a `system` notice. An in-progress
  task left with no assignee goes back to `todo`. A failure is logged, not raised,
  because the membership change is already saved. A departed assignee is never woken,
  even when a reopen or a released dependency makes its task live again: a change is
  judged as the members see the board, and the sweep then drops them.
- **The stall reminder** (`squads/stall.py`). When a turn in a squad ends while a task
  is still open, the leader gets one `system` message listing the open tasks, provided
  the squad is not stopped, nothing in the squad is running, no member has mail waiting
  or subagents, and no owner card, nor a call one approved that has not returned its
  outcome, waits on a session of the squad. The check follows the stop notice,
  and a session whose notice is still being sent counts as running, so the leader reads
  every notice first and is reminded only if it left the board as it was. A change to
  the board, other than a note alone, clears the flag, so the next reminder waits for one.
- **The prompt.** A session with open tasks is told of them each turn in an unsaved
  message, not in the system prompt ([LIFECYCLE.md](./LIFECYCLE.md)), so a compacted
  member still sees its task. The leader gets a line for every open task, a member its
  own with their descriptions. Under them come the newest 10 notes on those tasks, one
  line each; a member is not shown its own.
- **Restart.** A task's row and its mail are one commit. A crash after it leaves the
  wake unread, and boot delivers it once.
