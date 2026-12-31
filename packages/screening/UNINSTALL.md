# Uninstalling screening

`<pkg>` = this package's path as `chief-pkg list` prints it.

Screening is one skill file and a registry entry — removing it is quick. Note
that public-facing packages (e.g. build-imessage) rely on screening; don't
remove it while one is installed.

1. Delete the installed skill dir `skills/screening/` (leave the source under
   `<pkg>/` in place — that's how you'd reinstall).
2. Deregister: `uv run --project "$CHIEF_CODE" python -m chief.registry_apply screening --remove`.
3. Delete this `UNINSTALL.md` (`<pkg>/UNINSTALL.md`). Its absence
   is the signal the uninstall completed — but keep the rest of the bundled
   package source so screening can be reinstalled later.
4. No restart: the skill is gone within about five seconds.
