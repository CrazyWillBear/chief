---
name: self-update
description: Update yourself onto the newest core release and packages.
---

# Updating yourself

Core code is read-only on this box: you run a release, and everything you have
shaped about yourself lives in your instance, which an update never touches.

The `update` tool switches the code checkout to the newest release tag of
`update.source`, syncs its dependencies and restarts you into it. A release that
fails to boot is reverted to the one you were on. It then fetches the newest packages
into `data/packages/`; with `packages_only` it does just that and restarts nothing.

## Doing it

1. Call the `update` tool. It fetches and installs, so it can take minutes. Do
   not run `chief update` in the shell; that is the owner's terminal command.

2. Read what it says:

   - **`already up to date (vX.Y.Z)`** — stop here. Nothing to do.
   - **`updated to vX.Y.Z` … `restarting`** — do nothing more. Do not call
     `restart`.
   - **`vX.Y.Z is out; nothing has changed yet`** — the update waits for running
     subagents, up to `subagents.restart_wait_s` (600 seconds by default), and no new
     subagent starts meanwhile. Tell the owner what it waits for and end your turn: it
     goes on by itself, restarts you, and its outcome comes to the chat that asked
     first as a `[chief]` message, which you read like the answers here. If the owner
     wants it sooner, call `update` with `now=true`.
   - **`was tried here and reverted`** — stop. Tell the owner why, unless you have
     already told them about that release.
   - **`reverted`**, **`local commits`**, or any other error — stop and tell the
     owner what it said. Do not try to force the checkout; do not restart.
   - **`packages: …`** — comes after core's result. If installed packages changed, load
     the `package-manager` skill and do what the answer lists for each, after the
     restart if there is one. **`left as it is`** means the old packages stay: tell the
     owner the reason. That is no reason to repeat a core update that worked.

3. After the reboot, the restart notice on the thread reads either success or
   `failed its health check (…); reverted to …`. Tell the owner when it reverted
   and why, and do not retry that release on your own.

## When you may do this unattended

`update.autonomy` in `config.yaml`:

- **`off`** — only when the owner asks. A schedule firing does nothing but say so.
- **`clean-only`** (default) and **`full`** — update on the schedule.

The owner asking you directly is always allowed regardless of this setting.

Report the outcome on the owner's primary channel when the update came from a
schedule rather than from a conversation — a scheduled run has no human on the
other end of the thread it woke.
