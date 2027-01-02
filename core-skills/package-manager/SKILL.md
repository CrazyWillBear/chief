---
name: package-manager
description: Find, install, and uninstall capability packages (document-driven).
---

# Managing packages

A package is a directory with a `manifest.yaml`, an `INSTALL.md`, an
`UNINSTALL.md`, and usually a `skills/` dir. Discovery is a small CLI you run
through the `shell` tool; install and uninstall are **document-driven** — you
follow the package's own `INSTALL.md` / `UNINSTALL.md` using your file tools
(`read_file`, `write_file`, `edit_file`), the `shell` tool, and sometimes
`restart`. There is no install/uninstall tool.

## Discover — `chief-pkg`

Run it with the `shell` tool (its cwd is your instance dir, `~/.chief`, which
holds `config.yaml`, `secrets/`, `data/` and `skills/`; the code is elsewhere):

- `chief-pkg list` — every available package (bundled + cloned).
- `chief-pkg search <query>` — match by name/description.
- add `--installed` to either to see only what's installed.
- the `update` tool with `packages_only` — fetch the newest packages and list what
  each changed installed one needs. Nothing restarts.

Each line shows the name, `[installed|available]`, source (`bundled`/`cloned`),
and the **on-disk path** — read and edit the package right there. Bundled
packages live under `packages/` in the code checkout; cloned ones under
`data/packages/` in the instance, a clone of `packages_repo`. Bundled wins a name collision. In a package's own docs,
`<pkg>` means that path.

In the sandboxed shell `chief-pkg` shows the clone as it is and fetches nothing. No
cloned packages in the list, or one that may be old: call the `update` tool with
`packages_only` first. (In an unsandboxed shell every `chief-pkg` run fetches first,
and `chief-pkg update` does what the tool does.)

*Bundled* packages live in core's own git repo: only a core update (the `update` tool
without `packages_only`) moves them, and it restarts you.

## After an update — what a package needs

The answer names each installed package whose files changed. Do what it says there;
nothing in `skills/` or `config.yaml` has changed by itself.

- **copy its skill** — compare `skills/<name>` with the package's, keep the owner's and
  your own changes, and bring in the rest.
- **config.yaml / INSTALL.md / install.sh** — read the new files and do what is new, as
  for an install.
- **Python environment** — the owner's step: give them the command (below).
- **restart** — do it last. Its new hooks load only then. Until then, a server that
  starts again by itself may already run the new files.

## When the shell is sandboxed (the usual case)

The sandboxed shell has no network, and `config.yaml`, `data/installed.yaml`,
`classifiers/`, the package dirs and the code checkout are read-only to it.
Check before you install or uninstall:
`(: >> data/installed.yaml) && echo writable`. If that fails, **this section
overrides the steps below and every package doc**: run no `install.sh`,
`config_apply`, `registry_apply` or `chief.pkg.env` in the shell (an
`install.sh` would stop halfway).

- Read the `install.sh` and do its steps with `read_file`, `write_file` and
  `edit_file`. The owner is asked to approve each write to `config.yaml`,
  `data/installed.yaml` or `classifiers/`.
- `data/installed.yaml` maps each installed package to `source: bundled` or
  `source: cloned` (`{}` means none). Add or remove only this package's entry:

  ```yaml
  screening:
    source: bundled
  ```

- In `config.yaml`, merge into the block that is already there; never add a
  second one. Leave a classifier file that already exists as it is.
- A step that needs the network (`brew`), builds or removes a Python
  environment (`chief.pkg.env`), or changes a package dir is the owner's: ask
  them to run it in their own terminal. Give them the whole command, with real paths
  (`echo "$CHIEF_CODE"`), e.g.
  `cd ~/.chief && UV_PROJECT=<code> bash <package>/install.sh`.

## When a restart is needed

A `restart` cuts off open approval cards. It waits for running subagents first, but
only up to a limit, and none starts meanwhile. So do one only for what loads at boot.

- **Needed**, at install and removal: a package with hooks, an MCP server, gate
  entries or any other change to `config.yaml`, or one named in
  `typesafe.screen_tools`. Its `manifest.yaml` (`hooks`, `mcp_servers`,
  `config_keys`) and `install.sh` show which.
- **Not needed**: a package that brings only skills, even if its own doc still
  asks for one. A skill added, edited or removed is live within about five
  seconds.

## Install (follow the package's `INSTALL.md`)

1. `chief-pkg search <what the owner wants>` to find it and its path.
2. `read_file` its `manifest.yaml` (skills, config_keys, secrets) and its
   `INSTALL.md`. Gather anything the INSTALL.md marks as a **question** (handles,
   tiers, secrets) from the owner first, conversationally.
3. Do the INSTALL.md's steps. Your shell starts in the instance dir, which is
   not a uv project: add `--project "$CHIEF_CODE"` to any `uv` command a package
   doc gives without one. **Run the package's `install.sh`** when it has one (and
   the shell is not sandboxed), as
   `UV_PROJECT="$CHIEF_CODE" bash <package>/install.sh` — it is the
   deterministic path (skills, config keys, and the `data/installed.yaml`
   registry entry all land correctly); do not re-create its steps by hand. A
   package's Python dependencies go in its own environment (its `install.sh`
   builds it): never add them to core's `pyproject.toml`, and run its scripts
   with `uv run --project packages/<name> …`. For `secrets`, ask the owner to place each file under
   `secrets/` themselves — never have them paste secret values into chat.
4. Set config keys with
   `uv run --project "$CHIEF_CODE" python -m chief.config_apply dotted.key=<value>` (shell tool) — a
   deterministic deep-merge — or, sandboxed, with `edit_file` as above. Never
   shell-append blocks to `config.yaml`: a duplicated block fails the restart
   gate, and nothing rolls a bad value back
   (`data/config-history/` holds every config that booted healthy).
5. `restart` if the package needs one (above).
6. Verify before reporting success: `chief-pkg verify <name>` must print
   "fully installed" (it checks the registry entry, skills, config keys, and
   secrets), then confirm the capability with one real call.

## Uninstall (follow the package's `UNINSTALL.md`)

1. `chief-pkg search <name>` to find its path.
2. `read_file` its `UNINSTALL.md` and do its steps with your file tools — remove
   the installed skill dir, unset the config keys, delete its environment (if
   it has one) with
   `uv run --project "$CHIEF_CODE" python -m chief.pkg.env remove <name>`.
   **Last, deregister** with
   `uv run --project "$CHIEF_CODE" python -m chief.registry_apply <name> --remove`:
   a package no longer in `data/installed.yaml` is uninstalled. Never delete a
   file of the package's own folder, even if an older `UNINSTALL.md` says to.
3. `restart` if the package needed one (above).
