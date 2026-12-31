#!/usr/bin/env bash
# What each `chief` command runs. The command itself (command.sh, in /usr/local/bin)
# belongs to root and starts this as chief, so a new one arrives with an update.
# `uninstall` alone runs as the owner, for their sudo.
set -euo pipefail
cd "$(dirname "$0")/../../.."
UV_BIN="${UV_BIN:-$(command -v uv)}" || { echo "uv not found" >&2; exit 1; }

CMD="${1:-}"
case "$CMD" in
  run)
    # The Mac's service names a log. Opened here, as chief: its folder is chief's.
    # Only a regular file is written: a link leads elsewhere, and a pipe waits.
    log="${CHIEF_LOG:-}"
    if [ -L "$log" ] || { [ -e "$log" ] && [ ! -f "$log" ]; }; then rm -rf -- "$log"; fi
    [ -z "${CHIEF_LOG:-}" ] || exec >>"$CHIEF_LOG" 2>&1
    exec "$UV_BIN" run --frozen python -m chief.entrypoint
    ;;
  cli)
    shift
    exec "$UV_BIN" run --frozen python -m chief.cli "$@"
    ;;
  uninstall)
    # Your own environment for chief's code: chief's is inside its home.
    [ -O . ] || export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/chief/venv"
    exec "$UV_BIN" run --frozen python -m chief.install "$@"
    ;;
  status|update|check-updates|wizard|compact|squad|session)
    exec "$UV_BIN" run --frozen python -m chief.install "$@"
    ;;
  *)
    echo "unknown command: $CMD (try: chief help)" >&2
    exit 2
    ;;
esac
