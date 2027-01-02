# LIFECYCLE — how a message becomes a reply

The single most useful thing to hold in your head before changing anything in
core. Every inbound path converges on one callable, and every reply leaves
through the adapter named on the message that started it.

Symbols are named rather than line-pinned — this repo edits itself, so line
numbers rot. Grep the symbol.

## The one-line version

```
adapter (imessage | socket | web)  ─┐
monitor / cron wake ────────────────┼─→ Dispatcher.handle → Session.run_turn
                                    │        → agent.loop.run_turn → tool loop
                                    └────────────────← adapter.send(thread_key, text)
```

## 1. Boot wiring

`build_app` (`src/chief/boot/app.py`) runs phases in a fixed order:
`build_persistence` → `build_gate` → `_build_agent_core` → `register_native_tools`
→ `CommandSet` → `build_mcp` (`boot/mcp.py`) → `build_adapters`. `build_mcp`
also builds the OAuth broker and — only when some server has `auth: oauth` —
registers the login tools, `/login` / `/logout` and the "needs login" hint on the
core's registry, commands and hooks; `build_adapters` hands the broker to the web
app for `/oauth/callback`.

The closure cycle is deliberate: `tools_factory` references `dispatcher`, which
is constructed *after* it — late binding resolves at call time. Don't "fix" it
by reordering. `MonitorService` and `CronService` both receive `dispatcher.handle`
as their `wake` callable.

`App.start()` (`daemon.py`) then starts socket → cron → idle compaction → the
skills poller → web → MCP → imessage, last so no text is marked read before the
rest of the boot is up.
An `auth: oauth` server with no login does not fail or block here: it is parked and
`connect` returns 0 (see EXTENDING.md).

## 2. Inbound — three channels plus system wakes

All converge on `Dispatcher.handle` (`dispatch.py`).

### iMessage — `IMessageAdapter` (`adapters/imessage.py`)

1. `start()` loads the persisted rowid cursor. **Cursor 0 means first boot →
   jump to the max ROWID; history is never replayed.** If chief's own store can't be
   read, only iMessage is off: `state/imessage_problem` says why (shown by
   `chief status` and the sidebar), and it is tried again every 30 seconds.
2. `_poll_loop()` ticks every `poll_seconds` (default 2.0), swallowing per-tick
   errors so one bad row can't kill the poller.
3. `poll_once()` walks each configured store (`Store`, `imessage_cursor.py`)
   and runs `POLL_QUERY` (`imessage_store.py`) against a **read-only** sqlite
   URI (`mode=ro`) in a thread, `LIMIT POLL_BATCH_LIMIT`. Only inbound rows
   (`is_from_me = 0`) qualify, so chief's own sends never poll back.
4. Per row, **the cursor is saved BEFORE the turn runs**. This is the
   at-most-once invariant: a hard crash mid-turn drops that row rather than
   answering it twice. Graceful restarts drain instead (§6). A `stop()` lets the
   row in hand reach its queue first, for at most `STOP_LIMIT` seconds (twice that
   if a database call hangs), and takes no further row. The owner's texts queued by
   then are replayed at the next boot; other people's are not recorded, so they are
   lost.
5. The row becomes a `Message`; one with no text is skipped. The `Message`'s
   `at` is the row's `date`, when it was *sent*, so a backlog polled after
   downtime keeps its real times (the stamp's source, `sent_at` in
   `imessage_store.py`); a missing or implausible date falls back to the poll
   time.
6. With two stores (below), a row is skipped when the *other* store's poll
   already read the same guid (`has_guid`, `imessage_store.py`): a group chat
   both accounts are in holds each message once per store under one guid.
   "Already read" is an inbound row (`is_from_me = 0`) above where that store's
   cursor first started (`.base` beside the cursor file) and at or below its
   saved position, so whichever copy is read first wins, across restarts too.
   A saved position past the store's head was saved against another `chat.db`
   (`data/` moved, or the db rebuilt), so the store starts over at its head.
7. `resolve_approval()` is called **at poll stage, before enqueue** — see §5 for
   why that ordering is load-bearing.
8. `ThreadFifo.put()` (`imessage_fifo.py`) → a per-`thread_key` `asyncio.Queue`
   with a worker task spawned lazily. FIFO within a thread, parallel across.
9. That worker calls `dispatcher.handle(m, fire_restart=False)`, then
   `restart.fire_if_requested()` *after* the turn — safe, because the cursor is
   already durable.
10. At the end of each poll, `_check_read()` moves each owner's read mark to the newest
    point they have read. `poll_once` notes each one-to-one text the owner sent (its
    send time, in `_texted`). `_check_read` takes the later of that and what
    `read_up_to` (`imessage_store.py`) finds: the newest of the last `READ_SCAN_LIMIT`
    sends to the owner's chat that carry a `date_read` stamp. `mark_chat_read` then
    moves the mark there (see [Read marks](SUBSYSTEMS.md#read-marks)). A text held while
    the desktop was closed keeps the mark where it is until that text has gone out, and
    nothing dated before it went out moves the mark then. The check runs after
    the rows are queued, and also when a store could not be read. A mark that fails is
    logged, holds back neither a message nor another handle's mark, and is tried again
    on the next poll: a text stays in `_texted` until its mark is saved.

Chief has its own Apple ID, so its chat with the owner is an ordinary
conversation: the owner's texts are inbound rows from an `owner_handles` handle,
and chief's replies are its own sends.

The poll reads a **second** store when `imessage.owner_db_path` is set — the
owner's own `chat.db`, so monitors the owner already relies on keep working.
Each store keeps its own cursor (rowids are per-store). One row class is dropped
from that store and only that store: rows whose sender is in
`imessage.self_handles`. Those are **chief's own replies seen from the owner's
side**, ordinary `is_from_me = 0` inbound rows — delivering them would have chief
answer itself in a loop.

### Socket / CLI — `SocketAdapter` (`adapters/socket.py`), name `cli`

Unix socket at `config.socket_path`, newline-delimited JSON. In `{thread, text}`,
out `{type: delta|final, thread, text}`. `thread_key = f"cli:{thread}"` and
`sender="owner"` unconditionally — **a local socket connection is by definition
the owner**. The last connection to speak on a thread receives its replies. No
per-thread serialization at this layer; ordering comes only from `Session._lock`.

Client is `chief cli` (`cli.py`) — a client only, so quitting it leaves the
daemon running. It sends one line and waits for its reply; only a `/stop` typed
meanwhile goes at once.

### Web — `WebAdapter` (`web/adapter.py`) + `build_web_app` (`web/app.py`)

`POST /send` authenticates, builds a `Message(channel="web", sender="owner")`,
fires a task, returns 202 immediately (409 only for text to a finished session, which
the dispatcher refuses on every channel). A web-origin turn's outbound is
**broadcast to every open SSE client** through the `ObserverHub` (`hub.py`), not
addressed per-connection — every browser sees every frame and filters
client-side on the `thread` field. A completed turn on **any other** channel
emits one coarse `tick` frame to the same hub (`Dispatcher._tick`), so the
cockpit can watch a thread it isn't tapped into. The `WebAdapter` is now only the
`web:` origin channel; the old EventBus mirror it used to run is gone.

### System wakes

`MonitorService._fire` and `Firing.run` (`cron/firing.py`) construct
`Message(sender="system", ...)` and call `dispatcher.handle` directly. No channel
ingress, no bus publish (§3). Each due schedule runs as its own task, so a slow one
delays only itself and others that wake the same thread. A failed run, or a reply
that cannot be sent, is logged and never retried.

## 3. The bus — `bus.py`

`Event` is a frozen dataclass (`type`, `channel`, `payload`). `EventBus.publish`
iterates handlers **sequentially and awaits each**, wrapping each in try/except:
a failing handler can't block the others, but a *slow* one can.

Only publisher: `Dispatcher._publish`, type `"message.inbound"`. Only in-tree
subscriber: `MonitorRouter.on_event`.

**Publish invariant:** strangers are published but not dispatched; owner messages
are published *and* dispatched; `system` and `peer` senders are dispatched but **never
published** — that is what stops a monitor from waking itself. `MonitorService`
additionally early-returns on `sender == "owner"` to avoid double-waking.

## 4. Dispatch — `dispatch.py`

`Dispatcher.handle(message, fire_restart=True)`, in strict order:

1. `resolve_approval()` — if this answered a pending card, **return, no turn**.
2. Sender is neither owner nor system → `StrangerLog.log()` (metadata only,
   never content), publish, **return**. Strangers never run a turn.
3. `CommandSet.run()` — `str` result sends deterministically and returns;
   a `Message` result **rewrites the turn** (skill invocation); `None` means not
   a command.
4. Owner → `_publish`.
5. `_run_turn`.
6. `fire_restart and restart` → `fire_if_requested()`, after the reply is sent,
   or once the turn or its send has failed (a cancel never fires it).
   iMessage passes `fire_restart=False` and fires in its own worker instead.

`Dispatcher.deliver_outcome` is how a parked approval's outcome reaches its
thread. It records an empty system message in flight, queues a synthetic
`approval_result` call plus its result on the session, which stores the pair
once no turn is running (never inside a running turn's tool round), fires
any pending restart, then runs a turn with no user message, ends the record and
fires any restart the turn itself requested. The call that just settled may have
requested a restart, and the next turn's admission would otherwise block on it
forever. A message that restart holds may be ahead of the outcome's turn, or the chat
gone, so `RestartController.closing_card` also fires it without a turn, once the
outcome is stored or given up on and no answer is still being sent. Whichever turn holds the thread next stores what is queued and reads it, so
an outcome behind a queued message is answered with it. A turn that a restart holds
back has not begun, so an outcome is stored ahead of it: the restart waits for that,
from the card's closing on. After a restart, all cards of one thread that it cut off
are told in one turn (`restart/dropped_cards.py`), and a held card's leader just
before it. An outcome whose write fails stays queued for the thread's next turn; a
message being answered goes on without it. A death after the pair is stored
but before the turn runs leaves the record behind: the next boot's `replay` sees a
system message with no text and runs the owed turn (`Session.run_outcome_turn(resume=True)`, which does nothing
unless the transcript still ends on a message no turn has answered). Two
rare limits remain, as the queue is in memory: an outcome is lost if chief crashes or
stops before it is stored, or if a turn in its thread runs past the restart's
30-second drain limit (`DRAIN_TIMEOUT_SECONDS`); a forced `/compact` longer than that
counts the same. The record is then dropped, and the
card's row tells the thread that the call's result is unknown.

`_run_turn` resolves the adapter from `message.channel`, gets or creates the
session, wires `on_delta` → `adapter.send_delta`, and runs the turn. Error
handling splits deliberately: `ProviderError` surfaces `f"error: {exc}"` to the
owner because it is actionable (bad key, budget, model name); anything else
returns a generic message rather than leaking internals.

**Concurrency:** the dispatcher is *not* serial. Serialization comes from three
places — iMessage's per-thread FIFO worker, `Session._lock` per thread, and
`SessionManager._semaphore` globally (`max_concurrent_sessions`). Subagent
turns take a separate semaphore (`subagents.max_concurrent`, held only while a
subagent turn runs) and never call `enter_turn`, so a restart never waits on
them. A squad member's turns take `squads.max_concurrent` (the member semaphore) in
place of `SessionManager._semaphore`, so they never hold a global slot. A member's
subagent turns take `squads.max_subagents` slots, at most 3 per member (`MemberSlots`),
in place of `subagents.max_concurrent`.

**Quiet turns:** in a thread `owner_audience` rejects, `_run_turn` sends nothing
to the adapter — no deltas, final, notice, error — whoever triggered it (see
SECURITY.md, the non-owner output rule); hub frames still fire.

**Leftover inbox:** right after `session.run_turn` returns (no await between the
lock release and the take), anything delivered to the session too late for a
tool step starts a follow-up `system` turn as a tracked background task.

### The owner stops a turn — `/stop`

`/stop` (owner only; chief has no tool for it) and the web page's `POST /stop` end
one chat's running turn with `Session.stop_turn`. Neither waits behind that turn:
the web and socket run every message in its own task, `try_inject` runs `/stop`
before iMessage queues it, and it does not wait for a boot resume's hold.

The turn's long steps (a wait for a slot, compaction, the model and tool loop) each run
in a task of their own (`agent/stoppable.py`), and only that task is cancelled, with
`end_tasks`. No further tool call of a batch starts once a stop is asked, and no cancel
is sent while an injected message is being handed into the turn or a call's usage
recorded; a hand-over cancelled anyway puts the message back in the inbox, so it runs as
a turn of its own. The task holding the turn then stores what is not stored yet, drops
the in-flight record (so no restart brings the turn back), answers every open tool call
with `INTERRUPTED_RESULT`, keeps the text streamed so far and adds the notice `Stopped
by the owner.`, which is also the turn's reply. Once the turn has its answer a stop
changes nothing. A shell command ends with its process group, so its shell's background
jobs end too and the next call starts a fresh shell, its directory and variables reset;
the call's result says so. A card the turn was blocked on is withdrawn. A parked card
blocks no turn and stays open. A cut-off model call is counted in the budget and the
turn at the usage reported so far (Anthropic says it as the reply starts); OpenRouter
and the other OpenAI-compatible backends report it only at the end, so a stopped call's
cost there isn't counted. Queued messages and unread mail run next; subagents and a
squad's other members go on, and a member's leader hears of the end as of any other.

### Stop — `Dispatcher.aclose`

`App.stop()` calls it first, before any adapter or store closes. It stops new
turns from starting (a message that arrives then keeps its record for the next
boot) and cancels each running turn with `end_tasks` (`persistence/stopping.py`).
A task inside a database call (between a session's `__aenter__` and `__aexit__`,
see `persistence/db.py` `in_database`) is not cancelled: a cut-off read can keep its
lock after its connection closes, until it is garbage collected, which locks the next
boot in the same process out; a cut-off close can hang the loop at exit. That task is
looked at again every `STOP_DB_POLL`, and cancelled once it leaves the call. Otherwise
the cancel repeats every second for at most `STOP_LIMIT` seconds, because a task that
swallows a cancel would run on. A turn
still running after that is logged by thread and left, its record kept. While
stopping, a turn's error counts as a cancel: no error reply, no stored error,
and the record stays. Whoever cancels a task at a stop waits for it to end,
because a second cancel during a database call hangs the exit.

Everything else a stop cancels goes through `end_tasks` too, and so does the running
command of a schedule that a chat's delete ended (`CronService.forget`). Once the adapters are
closed, `Dispatcher.finish` ends the messages still short of a turn and lets the
refusal notices finish, and `ApprovalBroker.aclose` ends what waits on an open card,
all before `engine.dispose()`.

## 5. Session and the turn — `agent/session.py`, `agent/manager.py`

`SessionManager.get_or_create` resumes the transcript from the store, so history
survives restarts. Tools come from `tools_factory(thread_key, channel)`,
producing a per-session `GatedTools` wrapped in `McpVisibility` (opt-in and hidden MCP tools). Before handing the history back it runs
`_repair_interrupted`: it finds the *last* assistant message carrying
`tool_calls` (by role, not by tail position — a crash mid-way through a
parallel call leaves the tail on a tool-role message instead) and appends a
synthetic error result for each of its call ids missing a matching tool-role
result, so the transcript stays valid (the provider requires every tool_call
answered) instead of reporting that call `pending` forever — see
`SUBSYSTEMS.md`'s web UI section for the transcript-view side of this.

`Session.run_turn` nests locks in an order that matters:

```python
async with self._lock:            # per-thread, ordered
    async with self._semaphore:   # global concurrency cap
        await self._gate.enter_turn()
```

**The per-thread lock is taken BEFORE the global semaphore**, so turns queued on
one busy thread can't starve every concurrency slot.

A turn's end (even an errored one) stamps `last_turn_at` on the thread's session
row and reopens its idle stretch (`Session._stamp_turn_end`) — what idle
compaction counts from. A forced compaction (`/compact`, or the idle loop's) holds
this same lock, so an owner message that arrives meanwhile is told so (`on_compact`,
`COMPACT_NOTICE`) before it waits; everyone else's just waits.

`Session._one_turn` then:

1. Checks `budget.status()`. `EXHAUSTED` with no `downgrade_model` →
   `refuse_over_budget` commits the user message and a refusal to the transcript
   and **never reaches the provider**. Otherwise the downgrade model is swapped in.
2. `_maybe_compact()` → `Compactor.compact`, then `MessageStore.shorten` in one
   commit (the folded rows stay for the page and the `chat-history` skill), then in-memory history. The
   thread's own model writes the note from the whole transcript
   (`agent/compaction_note.py`); a `CompactionError` is logged and
   the turn goes ahead on the full history — a compaction that fails changes
   nothing. A request the model then refuses as too long (`loop.run_turn`'s
   `shorten`) is compacted by force and sent once more, mid-turn too, unless
   a stop came meanwhile; everything since the turn began stays word for word
   (tool output trimmed, which is all that happens when nothing is older than
   the turn), and the unsaved blocks and the turn's start are put
   back where they were.
3. `_assemble_system(turn)`, then commits the user message to the
   store immediately (never lost to a mid-turn crash) and builds the transcript
   (its order is below), recording a baseline index. The
   user message is built up front (`timestamps.user_message`) with the
   `Message.at` the dispatcher passes — when the text *arrived*, not when the
   turn got the lock — as its `stamp`; one that waited more than
   `BACKLOG_SECONDS` (60s) for its turn also says when it was read (now), so the
   model's clock is not the message's send time (`STAMP_NOTE`: its relative
   times still count from the send time, but nothing is scheduled before now);
   `refuse_over_budget` stores that same message.
4. Calls `agent.loop.run_turn`, which **mutates `transcript` in place** and, via
   the `on_commit` hook, persists each assistant turn and tool result to the
   store the instant it's produced (`Session._live_append`) — not batched at
   the end. This is what makes a tool call's `pending` state in the web
   transcript (`SUBSYSTEMS.md`) real: a thread read mid-turn sees the call
   committed before its result.
5. Slices new messages off the baseline, extends in-memory history (already on
   disk from step 4). If `run_turn` raises instead — a provider/network
   failure mid-turn — the same slice-and-extend still runs, in an `except`,
   before the exception propagates: whatever `_live_append` already
   committed stays in sync between the store and `self._messages` rather than
   orphaning the turn on disk with the in-memory copy never learning of it.
6. Runs `post_turn` hooks, then `settle_budget` (which may attach `result.notice`),
   then appends to that notice a line per setting a provider refused during
   the turn (`chief.provider.sampling`), clearing the thread's `/effort` if
   that level was the one refused.

**The system prompt is never persisted.** It is assembled fresh each turn, so
prompt, soul, instructions, session instructions and package edits take effect
on existing threads immediately.

`_assemble_system` composes, in order: the base prompt; a line naming the session's
instructions file (`data/sessions/<thread>/Instructions.md`, present even before the
file exists); how the session reaches the owner (`reach_text`, `agent/reach.py`), by
what it is now: a squad's member, a thread with someone else in it, proxied (nothing,
as its `<proxy>` section says it), the owner's iMessage thread (`TEXT_OWNER_RULE`: only
`text_owner` reaches them), or another of the owner's threads, and for a squad's
session how its own chat and the group chat are each answered; its `<squad>` and
`<proxy>` sections, if any; then the sections `<soul>` (`data/memory/Soul.md`),
`<instructions>` (`data/memory/Instructions.md`), `<squad_instructions>` (a squad's leader and members only: the squad's `Instructions.md`, read the same way from `squads/<folder>/`), `<session_instructions>` (the
thread's own `Instructions.md`) and `<skills>` (the skills index, read from the
cache that the skills poller keeps current; see ARCHITECTURE). Each section is a
one-line intro and a tagged body built by `render_section`, and an empty or
missing one is omitted. Each owner file is read by `read_owner_file`, which never
raises. The session file is read by `SessionFiles.instructions` on every turn,
with no cache. It is stripped and cut at 8000 chars, the cut ending with a marker
line. The iMessage plain-text style note is not in the base prompt: a new iMessage
thread's file is seeded with it when the thread's row is created (any other new thread's file starts empty), and it is
never re-seeded after that. An over-cap, unreadable or non-UTF-8 file gives the thread one owner
notice, on the turn that first reads it, and no repeat until the file reads clean
again. Agent writes under `data/sessions/` are judged rather than housekeeping, and a
write to a thread's `Instructions.md` or `Settings.yaml` is on the safety floor:
always an owner-only card. A symlinked thread folder is never read or written through: its files count as missing (defaults apply, owner told once), and removal or the orphan sweep unlinks the link.
Hook output is never in the system message.

Context hooks are run by `assemble_hook_messages`: `pre_turn` every turn,
`session_start` only on the thread's first turn of this process (once per
restart per used thread), and neither in a chat other people read, but for
a `pre_turn` hook registered with `other_people=True`, which runs only there. Each hook's name-sorted `<hook>` block (opening with
the `HOOK_HEADER` "automated context, not the user" line) goes into one of two
user-role messages by its `preserve_message` flag (default `False` for
`pre_turn`, `True` for `session_start`). The transcript sent is
`[system, *history, saved?, open tasks?, ephemeral?, user]`; unread mail follows the
user message, or stands in its place when no one typed.

- The **saved** message (marked `hook`, so the web view does not show it as the
  owner's words) is stored with the user message up front and joins
  `self._messages`: a normal transcript message from then on, sent on every
  later turn and folded by compaction like any other.
- The **open tasks** message is chief's own, not a hook's: a squad session's open
  tasks and the notes on them (`SquadView.open_tasks`), in a `<squad_tasks>` section.
  It is unsaved like the ephemeral one, and is not in the system prompt because a
  change there would resend the whole history uncached. `pre_tool` hooks, and so the
  auto-mode judge, are not shown it (`_without_tasks`, `hooks/pretool.py`).
- The **ephemeral** one is never stored or added to `self._messages`: the
  baseline is taken after the user message, so it is recomputed every turn,
  never builds up, and keeps its index across the turn's tool rounds.

All three are marked `injected`, so none counts as the message that starts a
turn. The Anthropic wire merges them and the user message into one user turn
(`_turns` joins any user message onto a preceding user turn); the system message
and history stay a stable, cacheable prefix. The
boot prompt's `HOOK_NOTE` tells the model what `<hook>` blocks are.

Hook safety: every hook runs under `asyncio.wait_for`; failures are logged and
dropped. `render_block` escapes `<hook>` tags in contributed text and slugs the
source attribute — contributed text may be attacker-influenced. A section body
has its section tags and the block tags (`BLOCK_TAGS`: `hook`, `group_chat`)
entity-escaped (`neutralize_tags`), so a file cannot close its own section or forge
another one. Since a real block shares a
user turn with the message after it, `for_model` escapes the same tags in every
user message not from the owner (a stranger, a peer, a wake, a subagent's
briefing); what is stored stays as said. A real group chat block (`GROUP_KEY`) is
exempt, as `squads/group_text.py` escaped the posts in it when it was built.

## 6. The tool loop — `agent/loop.py`

`run_turn` loops with no cap on model calls, until step 3 returns or `stop`, a cancel
or an error ends the turn:

1. `stream_once` (`agent/model_call.py`) iterates `provider.stream(...)` over
   `for_model(messages)`, asking for the thread's `/effort` level, else the
   default effort on the default model (the
   sampling policy decides what is actually sent); each `TextDelta` is
   awaited straight out to the adapter, each `ReasoningDelta` to
   `on_reasoning`. The terminal `Completion` is captured; a stream ending
   without one raises. A level a provider refused is not asked for again
   in the same turn.
   An empty *first* completion (no text, no tool calls) raises
   `ProviderError` after its usage is counted and appends nothing; an empty
   one later in the turn is stored as `EMPTY_TURN`. Where a tool
   answer is still owed (step 3) an empty first one is silence, not an error: it is
   reminded and not stored, and only an empty answer to that raises. An `error` chunk in an
   OpenAI-compatible stream raises too. A stream that closes before its finish signal
   (`[DONE]` or a non-null `finish_reason`; Anthropic's `message_stop` or `stop_reason`)
   raises as cut off, and its partial text is not stored.
2. Appends the assistant message — with its `reasoning`, display-only, when
   the model sent any, and marked `unsent` on the owner's own iMessage threads.
3. **No tool calls, and no owner message injected mid-turn waiting → return
   `TurnResult`.** The only success exit. With one waiting, the text answer
   goes out via `on_interim` and the loop continues on the injected text.
   Some input is owed an answer by tool (`Owed`, `agent/reply_reminder.py`): a post
   of the owner's that woke a squad's session needs one successful `group_chat` call,
   and anything else on the owner's own iMessage threads, whatever started the turn,
   one `text_owner` call. A turn about to end without it first gets one more model
   call with the matching reminder at the end of the request. A call a card stopped
   (`gate_text.CARDED`) counts as made, as a second would raise a second card. The
   group chat's asks for the call outright, as the owner's message there is always
   answered; the texts' one allows for a silence that was meant. Each batch of messages
   taken mid-turn (step 5) is owed its own answers, so a reminder comes at most once
   per batch, not once per turn. The reminder is never stored, and
   neither is a text-only answer to it; an answer that calls a tool is stored
   and the loop goes on. A spent budget skips it.
4. Per `ToolCall`: the key is `(name, canonical-json args)`. Seen more than
   `REPEAT_LIMIT` times *this turn* → refused with a course-correcting error
   string instead of running. Otherwise `tools.dispatch(call)`, then the
   `post_tool` hooks screen the result — annotate or veto — before step 5
   appends it. The repeat-limit refusal is not screened.
5. Appends the tool result (stamped as it lands), then any messages injected
   since — owner messages (`Dispatcher.try_inject`: a web interrupt; `send_now`: a
   queued message the web UI moves into the running turn, which gives up its own
   turn once taken; or an iMessage text taken at its poll stage while the
   thread's turn runs) and peer messages (`PeerRouter.send`) share the session's inbox — as user messages,
   each stamped with its own arrival time (`Injected.at`), not the tool
   boundary's (which it adds as its read time when the tool call kept it waiting
   past `BACKLOG_SECONDS`). The Anthropic wire folds such a user message into
   the tool-result turn. Then `stop()` returning True ends the turn with the
   last assistant text (a subagent's `finish`, or `SpendStop` once the turn
   has spent what the budget had left).

### Gate, then registry

`GatedTools.dispatch` (`gate.py`) decides before the registry runs. An unknown
tool name is recorded and passed through to the registry for a helpful error —
**a hallucinated name never raises an approval card**. See
[SECURITY.md](./SECURITY.md) for the decision table.

`ToolRegistry.dispatch` (`tools/registry.py`) **never raises**: `TypeError` becomes
a bad-arguments string, anything else becomes an error string. Tool handlers
follow the same rule — return error strings, don't raise.

A gate card on a web or iMessage thread does not block: the call returns the
pending notice, and once the card is answered, expired (48h) or withdrawn,
`gate_surface.approval_parker` settles it outside the turn and delivers its outcome
through `Dispatcher.deliver_outcome` as a tool result, never a user message. A
squad member's call may first be held for its leader, with no card shown (SECURITY.md,
"Held calls"). An approved `restart` therefore fires from that delivery, with the
outcome already stored, and the boot replays the turn it still owes. Every other card (a
gate card on cli, a tool's own; `approval_asker`) blocks its turn. Either card rides the
session's own channel, or, for a squad member, its leader's, or the proxy's of whichever
of them speaks to the owner through one (owner threads only — a non-owner thread's card
goes to the cockpit plus a pointer on the owner's primary surface) and mirrors to any
dashboard client tapped into that thread, answerable there by number (`POST /approve`;
see [SECURITY.md](./SECURITY.md#approvals--approvalspy), #267).

## 7. Reply out

The origin channel rides on `Message.channel`; `Dispatcher.adapter()` looks it
up, and a `KeyError` there is by design a wiring bug rather than a silent drop.

- **Deltas** stream during the turn via `on_delta` → `adapter.send_delta`.
  `Adapter.send_delta` is a deliberate **no-op default** (`adapters/base.py`) —
  iMessage doesn't stream; socket and web do.
- **Final** is `adapter.send(thread_key, result.text)`, then optionally a second
  send for `result.notice`.
- **On the owner's own iMessage threads** the model's deltas, interim answers and
  final text go to the cockpit only, marked `unsent`; its `text_owner` calls
  (`agent/text_owner.py`) are sent as they run. A text the owner got (its result
  is `TEXTED`) shows in the cockpit as a chief message where its tool step stood,
  live (a `text` frame) and from history; a failed one stays a tool step. What
  chief itself writes still goes out: `result.notice`, errors, command answers,
  and a `result.text` that is `from_host` (a budget refusal or stop, a stopped
  squad's reply).
- iMessage passes handle and text to JXA as **argv, never spliced into the
  script**.
- Socket writes to the writer stored for that thread; with no live connection the
  frame is logged and dropped.

## Invariants worth not breaking

1. **At-most-once (iMessage):** cursor persisted at read, before the turn.
2. **Restart fires at the outermost boundary** — dispatcher for socket/web, the
   iMessage worker after the cursor is durable — never inside `Session.run_turn`
   where the reply is still unsent. `enter_turn` holds new turns while
   `fire_if_requested` waits on idle, bounded by `DRAIN_TIMEOUT_SECONDS`, then
   ends the MCP servers and shells, then `os.execv`. An approved call, until its
   outcome is stored, and a scheduled command run outside a turn and count as one
   there (`outside_turn`), so an outcome is stored before any child process is ended.
   A restart due when a closed card's call ends is fired from there (`closing_card`).
   See [ARCHITECTURE.md](./ARCHITECTURE.md#restart).
   Owner/system messages the exec (or a crash, or `chief stop`) kills are
   recorded in `data/state/inflight_turns.json` (`restart/inflight.py`) by whoever
   first holds them: the iMessage FIFO at enqueue (the cursor is already
   saved), `Dispatcher.handle` at entry, `try_inject` from before its squad lookup
   until the running turn it was offered to has stored it (an inbox leftover, or a
   failed lookup, hands the record to the requeue path). A record is flagged `started`
   once its user message is stored and ends once the reply is sent, or on failure; a
   cancel, and any failure while stopping, keeps it. The next boot (`restart/resume.py`) holds each affected thread on
   the dispatcher before any adapter starts (a held thread takes no injections either),
   replays each never-started message verbatim
   through `Dispatcher.replay` (owner/system only, commands run, no second
   publish), and wakes each cut-off thread once with `RESUME_NOTE`.
   Records stay on disk until their resume ends them; one that dies again is
   given up on once it had started, and any chief has held for over an hour is
   dropped. A record keeps the message's arrival time (`at`: what the replayed
   message's stamp names — with the read time added, as for any message that
   waited — and an iMessage backlog polled after downtime arrived long before
   chief took it) apart from when chief recorded it (`recorded`: all
   that age counts from, so a restart right after such a backlog still replays
   it). Not covered: a message lost before chief records it (an iMessage row between
   cursor save and enqueue at an exec or a crash, or at a stop that its step outlasts,
   a web request before `handle` runs), peer
   messages and group chat posts (their own saved rows cover them: boot wakes every
   session with unread mail or an unread post that was to wake it), and a
   reply whose send the exec cuts short (the thread is woken instead).
3. **Approval answers must be consumed before enqueue** on any channel with a
   serialized per-thread worker — otherwise the answer queues behind the very
   turn it would unblock. This is a fixed deadlock, not an accident.
4. **Ordering:** iMessage is FIFO per thread, parallel across threads. Socket and
   web have no adapter-level ordering. Bus delivery is serial and awaited.
5. **Chief never reads its own words as input.** The poll takes only
   `is_from_me = 0` rows, and drops `imessage.self_handles` rows from the owner's
   store, where chief's replies look inbound.
6. **Group chats** are the one case where `thread_key` (the chat identifier) and
   `sender` (the raw handle) differ. Groups take the stranger path on purpose:
   published for monitors, never answered. A group `sender` must **never** map to
   the owner — it would let anyone in the group present as the owner, and would
   reply to a thread the one-to-one send path can't address.
7. **Web SSE is a broadcast, not a route.**
