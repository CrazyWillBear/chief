---
name: self-update
description: Update yourself onto the newest core release.
---

# Updating yourself

Core code is read-only on this box: you run a release, and everything you have
shaped about yourself lives in your instance, which an update never touches.

`chief update` fast-forwards the code checkout to the newest release and syncs
its dependencies. It restarts nothing — the old code keeps running until you
call `restart`.

## Doing it

1. Run the command through the shell tool, with a generous timeout — it fetches
   and installs:

   ```
   chief update
   ```
   (or `uv run --project "$CHIEF_CODE" python -m chief.install update` if the launcher is not on PATH)

   Use `timeout=600`; the default shell timeout is far too short for this.

2. Read what it says:

   - **`already up to date (vX.Y.Z)`** — stop here. Nothing to do.
   - **`updated to vX.Y.Z`** — `restart` with the reason `update to vX.Y.Z`.
   - **`local commits`**, or any other error — stop and tell the owner what it
     said. Do not try to force the checkout; do not restart.

## When you may do this unattended

`update.autonomy` in `config.yaml`:

- **`off`** — only when the owner asks. A schedule firing does nothing but say so.
- **`clean-only`** (default) and **`full`** — update on the schedule.

The owner asking you directly is always allowed regardless of this setting.

Report the outcome on the owner's primary channel when the update came from a
schedule rather than from a conversation — a scheduled run has no human on the
other end of the thread it woke.

## Cutting a release (owner's machine, not yours)

`chief release [major|minor|patch]` is the upstream side: it refuses a dirty
tree or a red done-check, bumps the version, tags `vX.Y.Z`, pushes, and
publishes a GitHub Release. Do not run it on a box — a box consumes releases,
it does not cut them.
