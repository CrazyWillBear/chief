# Uninstalling auto-tool-approval

1. Optionally delete `classifiers/tool-approval.md` and
   `data/hooks/auto-tool-approval/modes.json`. Keep the classifier if the owner
   edited it. The decision records in `data/hooks/auto-tool-approval/records/`
   delete themselves within 7 days; to drop them now, the owner runs
   `rm -f ~/.chief/data/hooks/auto-tool-approval/records/*` in a terminal
   (chief's shell cannot). Keep the folders.
2. Deregister: `uv run --project "$CHIEF_CODE" python -m chief.registry_apply auto-tool-approval --remove`,
   so the boot loader stops registering its hook and commands. This marks the
   uninstall finished.
3. `restart`. Every thread is back to approval cards.
