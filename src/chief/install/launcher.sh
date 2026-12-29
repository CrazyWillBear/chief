#!/usr/bin/env bash
# What the `chief` command does. install.sh puts a two-line `chief` on the PATH
# that names uv and runs this file, so a new command arrives with an update.
#
# Everything runs as the account that owns this checkout, which is chief's:
# through sudo when that isn't you. Only what needs your own sudo runs as you.
set -euo pipefail
cd "$(dirname "$0")/../../.."
UV_BIN="${UV_BIN:-$(command -v uv)}" || { echo "uv not found" >&2; exit 1; }
# shellcheck disable=SC2012  # stat has no spelling both macOS and Linux take
CHIEF_USER="$(ls -ld . | awk '{print $3}')"

as_chief() {
  if [ "$(id -un)" = "$CHIEF_USER" ]; then
    exec "$UV_BIN" run --frozen python -m "$@"
  fi
  exec sudo -H -u "$CHIEF_USER" "$UV_BIN" run --frozen python -m "$@"
}

CMD="${1:-help}"
case "$CMD" in
  run)
    as_chief chief.entrypoint
    ;;
  cli)
    shift
    as_chief chief.cli "$@"
    ;;
  start|stop|uninstall)
    # Your own environment for chief's code: chief's is inside its home.
    if [ "$(id -un)" != "$CHIEF_USER" ]; then
      export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/chief/venv"
    fi
    exec "$UV_BIN" run --frozen python -m chief.install "$@"
    ;;
  status|update|check-updates|release|wizard|compact|squad|session)
    as_chief chief.install "$@"
    ;;
  help|-h|--help)
    cat <<'USAGE'
chief — personal AI agent
  chief run        run the daemon in the foreground
  chief start      start the daemon (autostart service)
  chief stop       stop the daemon
  chief status     service + web UI state
  chief update     switch to the newest release (reverts if it fails to boot)
  chief check-updates  is a newer core release out? (no changes)
  chief release <major|minor|patch>  cut a release (upstream repo only)
  chief wizard     re-run the first-run wizard (password / key / budget cap)
  chief cli        chat with chief in this terminal
  chief compact <thread> [focus]  force-compact a thread's history now (via the
                          daemon), optionally steering what the note keeps
  chief squad ...  manage squads, as /squad in chat (e.g. squad list --json)
  chief session ...  manage web sessions, as /session in chat (list, new, delete)
  chief uninstall  remove service + launcher (--purge-data removes data too)

Chief has its own account, so these ask for your password unless you are in it.
USAGE
    ;;
  *)
    echo "unknown command: $CMD (try: chief help)" >&2
    exit 2
    ;;
esac
