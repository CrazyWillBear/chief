# Uninstalling obsidian-memory

`<pkg>` = this package's path as `chief-pkg list` prints it.

This turns off vault memory. The subpackage code stays in core
(`<pkg>/src/`); uninstall unwires the hook, config, deps,
and skill, so it can be re-enabled later by reinstalling. It never touches the
vault itself — the owner's notes are theirs, and the folders of chats with other
people (`people/<name>/`) stay too. Those chats just stop seeing and writing them.

1. Deregister: `uv run --project "$CHIEF_CODE" python -m chief.registry_apply obsidian-memory --remove`, so the boot
   loader stops registering its hook.
2. Clear the config: in `config.yaml`, remove `mcp_servers.chatnotes` and
   `mcp_servers.vault`, the `mcp_chatnotes_write`, `mcp_vault_search` and
   `mcp_vault_save` entries of `gate.approved`, and the `obsidian_memory:` key
   (`edit_file` them out). Ask first whether a reinstall is likely: if so, keep
   `obsidian_memory.chat_folders`, which says whose folder is whose. Without it the
   chats lose their folders, and a reinstall recalls what is there as the owner's own,
   but for the notes a chat wrote, which say so in their front matter.
3. Remove the Python dependencies you added at install (reverse of INSTALL step
   6): drop `chief-obsidian-memory` from `[project.dependencies]` if you added
   it there, and run `uv sync --project "$CHIEF_CODE"` with the `shell` tool. Leaving it dev-only is
   fine — it just won't load in production.
4. Delete the installed skill dir `skills/obsidian-memory/`.
5. Optionally delete the persistent index at `data/hooks/obsidian-memory/` (the
   shell's; `data/state/hooks/obsidian-memory/` is chief's, for the owner to delete) to
   reclaim disk — it is one SQLite file (plus its WAL sidecars) per vault, and
   it rebuilds itself from the notes on the first search after a reinstall. The
   **vault is never touched** — do not delete the owner's notes.
6. Delete this `UNINSTALL.md` (`<pkg>/UNINSTALL.md`) — its
   absence signals the uninstall completed.
7. `restart` to bring the change live.
