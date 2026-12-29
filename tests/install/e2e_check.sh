#!/usr/bin/env bash
# Checks a chief the installer just set up (.github/workflows/installer-e2e.yml).
set -euo pipefail
export PATH="/usr/local/bin:$PATH"

echo "--- chief status answers from the owner's account"
chief status
echo "--- the daemon runs as chief, never as the owner"
pgrep -u chief -af chief.entrypoint
test "$(pgrep -cf chief.entrypoint)" = "$(pgrep -u chief -cf chief.entrypoint)"
echo "--- the instance is in chief's home, closed to others, and nowhere else"
sudo test -f /home/chief/.chief/config.yaml
test "$(sudo stat -c %a /home/chief/.chief)" = 700
test ! -e "$HOME/.chief"
test ! -e /opt/chief/config.yaml
echo "--- web UI serves the login page at /"
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8130/)" = 200
echo "--- the wizard-set password logs in, and chat renders"
jar=$(mktemp)
test "$(curl -s -o /dev/null -w '%{http_code}' -c "$jar" \
  --data-urlencode "password=$CHIEF_OWNER_PASSWORD" http://127.0.0.1:8130/login)" = 303
grep -qi chat <<< "$(curl -sf -b "$jar" http://127.0.0.1:8130/)"
echo "PASS"
