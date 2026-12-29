#!/usr/bin/env bash
# Checks a chief the installer just set up (.github/workflows/installer-e2e.yml).
set -euo pipefail
export PATH="/usr/local/bin:$PATH"

# expect WHAT WANTED GOT: say each check, and which one failed.
expect() {
  if [ "$2" = "$3" ]; then
    echo "ok: $1"
  else
    echo "FAILED: $1 (wanted '$2', got '$3')" >&2
    exit 1
  fi
}
there() { if sudo test -e "$1"; then echo there; else echo absent; fi; }
status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

chief status
pgrep -u chief -af chief.entrypoint
expect "every daemon process is chief's" \
  "$(pgrep -cf chief.entrypoint)" "$(pgrep -u chief -cf chief.entrypoint)"
expect "the uv chief runs is root's" root \
  "$(stat -c %U "$(pgrep -u chief -af chief.entrypoint | awk '$2 ~ /\/uv$/ { print $2 }')")"
expect "the instance is in chief's home" there "$(there /home/chief/.chief/config.yaml)"
expect "and closed to others" 700 "$(sudo stat -c %a /home/chief/.chief)"
expect "the owner has none" absent "$(there "$HOME/.chief")"
expect "the checkout holds no config" absent "$(there /opt/chief/config.yaml)"

web=http://127.0.0.1:8130
expect "the web UI serves its login page" 200 "$(status_of "$web/")"
jar=$(mktemp)
expect "the wizard-set password logs in" 303 "$(status_of -c "$jar" \
  --data-urlencode "password=$CHIEF_OWNER_PASSWORD" "$web/login")"
grep -qi chat <<< "$(curl -sf -b "$jar" "$web/")"
echo "PASS"
