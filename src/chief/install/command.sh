# The `chief` command. install.sh writes it to /usr/local/bin, owned by root, below
# a few lines that name chief's account (CHIEF_USER), its code (REPO_DIR), uv
# (UV_BIN) and the Mac's system-level job (MAC_JOB).
#
# Chief can change its own code, so this runs none of it as you: it switches to
# chief's account first, or asks the system to start or stop the service. Only
# `uninstall` runs chief's code as you, for the sudo it needs.
set -euo pipefail

as_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }

service() {
  if [ "$(uname -s)" != Darwin ]; then
    as_root systemctl "$1" chief.service
    return
  fi
  local plist="$MAC_JOB" domain=system home
  if [ ! -e "$plist" ]; then
    # Chief uses iMessage or a browser, so its job is in its own login.
    eval "home=~$CHIEF_USER" # an account name is letters, digits, _ and -
    plist="$home/Library/LaunchAgents/com.chief.daemon.plist"
    domain="gui/$(id -u "$CHIEF_USER")"
  fi
  if [ "$1" = start ]; then
    as_root launchctl bootstrap "$domain" "$plist" 2>/dev/null || true # loaded already
    as_root launchctl kickstart "$domain/com.chief.daemon"
    return
  fi
  as_root launchctl bootout "$domain/com.chief.daemon"
  # It returns while the job is still ending, and a start then fails.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    as_root launchctl print "$domain/com.chief.daemon" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
  echo "chief is still stopping" >&2
  return 1
}

body="$REPO_DIR/src/chief/install/launcher.sh"
case "${1:-help}" in
  start) service start && echo "started." ;;
  stop) service stop && echo "stopped." ;;
  uninstall) UV_BIN="$UV_BIN" exec /bin/bash "$body" "$@" ;;
  help | -h | --help) cat "$REPO_DIR/src/chief/install/usage.txt" ;;
  *)
    if [ "$(id -un)" = "$CHIEF_USER" ]; then
      UV_BIN="$UV_BIN" exec /bin/bash "$body" "$@"
    fi
    exec sudo -H -u "$CHIEF_USER" env UV_BIN="$UV_BIN" /bin/bash "$body" "$@"
    ;;
esac
