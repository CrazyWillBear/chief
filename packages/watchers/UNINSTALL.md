# Uninstalling watchers

`<pkg>` = this package's path as `chief-pkg list` prints it.

1. Delete every schedule that runs a watcher script (`schedule` tool,
   action=list then delete).
2. Delete the installed skill dir `skills/watchers/` and the state dir
   `data/watcher-state/`.
3. Deregister: `uv run --project "$CHIEF_CODE" python -m chief.registry_apply watchers --remove`.
4. Delete this `UNINSTALL.md` (`<pkg>/UNINSTALL.md`) — its
   absence signals the uninstall completed.
5. No restart: the skill is gone within about five seconds.
