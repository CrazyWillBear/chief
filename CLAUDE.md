# CLAUDE.md

> **Read first:** [`STYLEGUIDE.md`](./STYLEGUIDE.md) — code conventions, follow on every change.
>
> **Plan / roadmap:** [`DESIGN.md`](./DESIGN.md) — target architecture for the greenfield
> rewrite (minimal core, packages, an agent that extends itself). Read it before starting work.

Project-specific rules only. The universal working rules — boundaries, when-stuck,
secrets, done-honesty — live in the global `~/.claude/CLAUDE.md` and apply underneath
this. Only add a rule here when it differs from, or isn't covered by, the global.

## Run story (host-native)

Core runs natively on this machine — no containers; the database is made, and upgraded,
at boot (a change to the models needs a step, `docs/OPERATIONS.md`). Fresh-machine setup is the one-liner (`bootstrap.sh` →
`install.sh`, README.md; `--no-service` / `--no-launch` / `--non-interactive`,
the last Linux only; reruns are safe). Chief **always** runs as its own system
account, with its own Apple ID if it uses iMessage: the installer creates the
account, then does everything else as chief (deps, wizard, instance in chief's
`~/.chief`), and starts it as a system-level service. iMessage and a browser need
chief's desktop on a Mac, so a second job there takes chief over once somebody opens it.
The daemon refuses to boot as anyone else; **to run it from a clone, set
`CHIEF_DEV=1`** (`CHIEF_DEV=1 CHIEF_HOME=/some/dir uv run python -m chief.entrypoint`;
tests set it themselves). `docs/OPERATIONS.md` has the account, the desktop login
and the boot check. Lifecycle via `chief start|stop|status|update|uninstall`; the
command is root's and switches to chief's account before running code from the checkout.
Upstream cuts tagged releases with
`scripts/release.py major|minor|patch`; core code is **read-only** on a box, so
`chief update` (and chief's card-free `update` tool, which also restarts) switches
the checkout to the newest release tag of `update.source` and syncs deps, and a
release that fails its boot health check reverts itself. The `self-update` skill
drives that; `docs/OPERATIONS.md` has the mechanics. The
checkout holds only code: the instance (config, secrets, data, skills, agents, classifiers)
lives in `~/.chief` (or `CHIEF_HOME`), which every chief process moves into as it
starts (`chief/home.py`), so instance paths stay relative and code-owned files
are anchored with `code_dir()`. Boot seeds the instance from `core-skills/`,
`core-classifiers/`, `core-agents/` and installed bundled packages' `classifiers/`,
and replaces a copy only while it is still an unedited older version, so a change
there reaches existing boxes; an edited classifier keeps its wording and only gains new
`checks`. `core-memory/Soul.md` is only written where the instance has no Soul,
never over one. A core file listed in `_RETIRED` (`chief/instance_seed.py`) is
removed when unedited; any other core file no longer shipped stays. Attach the
plain-REPL socket client with `chief cli`, or `uv run chief-cli` from a clone
(`--socket` overrides `socket_path`); it is only a client, so quitting it leaves
the daemon running. The web UI serves in-process at `http://127.0.0.1:8130`
(`web_*` config keys) — owner-password chat + approvals + monitors, server-
rendered, fail-closed without a password. Capabilities beyond core (channels,
Google, memory) are packages the agent installs in chat (`packages/` bundled,
more from the chief-packages repo).

## Packages live in chief-packages, not here

`packages/` is for the few packages that **must** ship atomically with core —
ones whose skills document core internals, so a split repo would let the two
skew (`screening`, `build-imessage`, and `auto-tool-approval`, which decides
the gate's calls through the `pre_tool` seam). Everything else
belongs in the chief-packages repo.

`obsidian-memory` and `watchers` are also still bundled but have **not** been
judged against that rule either way — they were simply outside the scope of
the ten-package move. Decide before treating their presence here as precedent.

**Adding a new package to this repo needs the owner's explicit approval.** Ask,
and say why it can't live in chief-packages. Default answer is chief-packages.

## Before writing code

Use Explore subagents and other search tools as needed to find existing code
first, so nothing gets duplicated (STYLEGUIDE.md, "No duplicated code").

## Definition of done

The project's full check — the global done-rule points here for the exact commands. All
must pass before any task is "done". Run it with `scripts/check.sh` (`-j N` sets how many
test groups run at once; default the core count). It runs the four commands below, the
browser tests when a browser is installed, and pytest in parallel groups:

```
uv run pytest
uv run ruff format --check .
uv run ruff check .
uv run mypy .
```

## Keep these docs current

Treat `CLAUDE.md` and `STYLEGUIDE.md` as living docs, not write-once boilerplate. As part
of a change that makes a rule here stale, wrong, or redundant, prune or rewrite it in the
same change; add a rule when a real, recurring need shows up. Keep it tight — fewer,
sharper lines beat an accreting pile. (This project directive overrides the global
ask-first-before-editing-docs rule for these two files.)
