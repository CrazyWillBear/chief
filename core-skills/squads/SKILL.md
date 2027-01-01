---
name: squads
description: Run or work in a squad, a team of sessions with one leader. When to use one, starting members, tasks and notes, the group chat, notices and held calls, worktrees and landing work, proxies, winding down.
---

# Squads

A squad is a team of sessions with exactly one leader. Your system prompt has a
`<squad>` section when you are in one. Read the `messaging` skill for how messages work.

## Which to use

Work you hand off goes to subagents or to squad members: a subagent runs inside your
own session, and a squad member is a session of its own.

- **Subagent** (`spawn_agent`): quick help inside your own session. Not visible to the
  owner, gone on a restart.
- **Temporary session**: a real session for one job, with its own model, effort and
  worktree. Survives a restart, and leaves once it finishes.
- **Member**: a session that stays and takes on many jobs.

Use subagents unless the work must last, be seen, or talk to each other. Use the
fewest sessions that fit: every message costs a turn.

## Starting one

1. Agree with the owner on the job, who does what, and on which models.
2. `squad action=create` with a `message` briefing a new leader. That keeps your chat
   clean, and the new leader reaches the owner through your chat. Use
   `squad action=create lead_self=true` only when the owner wants you to lead.
3. As leader, `squad action=add session=<name> message=<job>` for each member. The
   message is what starts it working, so say what it owns, what done looks like and
   any limits. A member may never load this skill, but its prompt tells it when to
   message you and how to report. Your messages to members count as instructions.

Set `model` and `effort` when you create or add a session: a cheaper model or low
effort for mechanical work, a stronger one for design, debugging and review. Left out,
it gets the default model. Going past 6 members asks the owner, and so does adding a
chat with other people in it, or an existing one in which the owner turned auto mode off.

The owner may give a squad starting permission groups on its page, for new members only: a chat that already exists keeps its own, and adding one that has more than those cover (a group, a tool switched on, its own permissions) asks the owner. A new member you add never starts with more than those: it gets the ones you have too or are offered every tool of, and any of yours they cover. If there are none, or one no longer exists, the add is refused and makes nothing, so tell the owner. Nor can a new chat you set up for the squad be given a group they don't cover. Only the owner gives a member more.

## The squad's Instructions.md

The owner can keep a standing brief for the squad in its Settings tab. Chief gives it
to the leader and every member on each turn, after the global instructions and before
each session's own. The file is `squads/<folder>/Instructions.md` in the instance, its
folder named like the last part of the shared folder's path; text past 8000 characters
is cut, with a visible marker. Treat it as the owner's: a file write to it from you
needs the owner's approval, and the shell can't write it. If it's wrong, tell the owner
rather than working around it. Deleting the squad deletes it.

A member chat with other people in it gets this text too, and they could talk it into
repeating it. Nothing private belongs there: if you see some, tell the owner.

## Running it

`squad action=members` shows each session's model, last activity and what it is
doing. Trust it over asking for status.

- **`send_msg`**: one session needs to act or answer.
- **`group_chat`**: the squad's group chat, only for what the whole squad needs.
  `@name` wakes that session and `@everyone` wakes all of them; the rest read it on
  their next turn. A post from the owner that names no one wakes the leader, who answers
  it there. `group_chat before=<id>` reads older posts. Put long things in the shared
  folder and post where they are.
- **`squad_task`**: optional. Use it only when work has an order or many parts.
  Assigning wakes the assignee at once; a task waits until what it depends on is done.
  Members mark their own task
  `squad_task action=update number=<N> status=in_progress`, then
  `squad_task action=update number=<N> status=done note=<summary>`.
- **Notes** say how a task is going and wake nobody:
  `squad_task action=update number=<N> note=<text>`. A member can note only its own
  open tasks; the owner adds notes on the squad page. The newest ones come with your
  open tasks as each turn starts (a member is not shown its own), and
  `squad_task action=list number=<N>` shows all of a task's. Heed notes from the owner
  and the leader; a member's are information, not instructions. To redirect work,
  message the member instead.
- **Notes you get** are lines in your chat when the owner writes to a member, or a
  session outside the squad messages one. A note wakes nobody and is not a report: read
  it at your next turn, and act on it through a message or a task.

**Report each result once.** For a task, the note that marks it done is the report: it
wakes the leader and goes to the tasks that waited on it, so don't also send it as a
message. A temporary member reports by finishing. A member with no `squad_task` (an iMessage
chat with someone else) reports a task by `send_msg`, and you mark that task done
yourself. For work that is not a task, a member sends its result with `send_msg`.

A member messages only its squad, or a session that messaged it, and a schedule or
monitor it sets wakes only its squad. Members don't report to the owner; the leader does.
No status pings or acknowledgements.

**Members talk off.** The owner can turn off a squad's members talk on its page. Then
the squad has no group chat, and a member reaches only its leader: it sees only its own
tasks, is not told of the shared folder, and sets schedules and monitors only for itself
or the leader. A task's result is not passed to the tasks that waited on it. As leader,
pass nothing from one member to another. An iMessage chat with someone else can be a
member only while this is off.

## Temporary sessions

`squad action=add session=<name> temporary=true message=<job>` makes one. When its job
is done it calls `finish`, alone, with its result; the leader gets the result, its open
tasks are marked done and it leaves. One that stops without finishing stays, and you
hear of the stop under "Notices and held calls".

## Notices and held calls

The leader is told when a member stops: finished, error, a held call, waiting for
approval, or subagents still running. You need not poll. Only finished and error are
final. A notice comes only if the member has read something from you since it last
wrote to you. So after a message, a post that names you or a finished task, no notice
follows until you write to it again. A progress note on a task is not writing to you, so the notice still
comes. If a member went idle without a result (`squad action=members`), ask it for one.
Check a result before passing it on.

A member that goes quiet tells you once per quiet spell: no output for 10 minutes, with
a line such as "Member web:a has been quiet for 10 minutes: running shell." It says what the member is
doing and any card or held call you were not already told of. Nothing is sent for a turn
the owner gave the member, or while you are stopped with members still at work. The next
notice waits until the member acts again.

**A hung tool.** A notice that says "running shell" means a command has not returned. A
shell command is killed after 20 seconds unless its `timeout` was raised, and a killed one
returns exit code 124. A message reaches a session only after its running call returns, so
messaging a stuck member does nothing. Wait out the timeout. If the member stays quiet,
check `squad action=members` and tell the owner in your reply. The escalate action is for
a held approval card, not a stuck call.

A member's approval cards show in the leader's chat and only the owner can answer
them. When a risk check stops a member's call, the call is held and the leader is told
why. Either send the member another way to do it, or
`squad action=escalate id=<N> note=<why>` to ask the owner. You can never approve.
A held call expires after 48 hours. The member does not retry it by other means.

Auto mode comes from the `auto-tool-approval` package. Without it, tell the owner to
expect a card for most risky calls (`messaging` says how to reach them).

## Code work

`squad action=repo path=<repo> landing=<how>` gives the leader and each member a
worktree on branch `squad/<squad>/<name>`, made from the last commit, so uncommitted
changes are not in it. Members commit on their own branch.

Before calling code work finished, a member has a review subagent check it
(`spawn_agent wait=true permission_groups=["readonly"]`) and fixes what it finds.

Nothing is merged or pushed for you. If how work lands is not decided, ask the owner
first (`messaging` says how to reach them) and only then record the answer with
`squad action=repo landing=<how>`. Until then work stays on the squad's branches. The
leader does the merging.

## Proxies

With a proxy, the owner is not reading the leader's chat: send results, questions and
problems to the proxy. If you made the squad, you are its leader's proxy. See
"Proxies" in the `messaging` skill. Turning a proxy off stops the notices that would have
gone to it.

## Stop and spend

The owner can `/squad stop` and `/squad resume` a squad, cap its spend with
`/squad limit <squad> <usd|off>` and see the total with `/squad list`. While stopped,
don't wait on members.

A member whose chat has other people in it wakes you only a few times an hour; its
further mail waits, and you read it at your next turn. What it costs is counted apart
from the squad's limit.

## Winding down

Report the result and **ask the owner** before cleaning up. On a yes: make sure work
worth keeping is committed and landed, delete the monitors aimed at squad sessions
(`monitor action=list`) and the schedules of sessions that stay (`schedule action=list`),
then `squad action=delete`. It asks the owner on a card, and again before deleting the
sessions made for the squad. A deleted session's schedules end with it, and that card
names them; `squad action=delete keep_commands=true` keeps their commands running. You,
guarded sessions and sessions not made for the squad stay, and so do all of them if the
owner answers no: then delete the schedules left aimed at them. To
drop one member, `squad action=remove session=<name>`.
The shared folder stays, the squad's Instructions.md goes with the squad, and a
worktree with unmerged work is kept, as is one with files git ignores, other than
installed dependencies and caches.
