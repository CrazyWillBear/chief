#!/usr/bin/env bash
# The full done-check: ruff format and check, mypy, and pytest split into groups
# that run at the same time, plus the browser tests when a browser is installed.
#
# Usage: scripts/check.sh [-j N] [GROUP...]
#   -j N   run at most N groups at once (default: the number of cores)
#   GROUP  run only these groups (default: all); CI gives each of its jobs a few.
#          "browser" is every browser test in one group; CI runs them as browserN.
# With CHIEF_REQUIRE_BROWSER set, a missing browser fails instead of skipping.
#
# Each group gets its own TMPDIR, removed when the group ends or the script is
# stopped. Logs and the summary stay in a run folder under $TMPDIR (default /tmp).
# A run killed outright (SIGKILL) can't do that, so the next run clears its folders.
# Exit status: 0 if every group passed, 1 if one failed or did not start, 2 on bad
# usage. Stopping the script (Ctrl-C, TERM, HUP) stops every process it started.
# Written for bash 3.2 and BSD tools as well as GNU: no mapfile, no wait -n.
cd "$(dirname "$0")/.." || exit 1

usage() { echo "usage: scripts/check.sh [-j N] [GROUP...]" >&2; }

slots=$(getconf _NPROCESSORS_ONLN)
while getopts j: opt; do
  case $opt in
    j) slots=$OPTARG ;;
    *) usage; exit 2 ;;
  esac
done
shift $((OPTIND - 1))
case $slots in
  ''|*[!0-9]*) usage; exit 2 ;;
esac
[ "$slots" -gt 0 ] || { usage; exit 2; }

# A "group file" line for each test file, so each lands in exactly one group. A new
# folder falls into rest or top. deal hands a slow set out over that many groups in
# turn, so that each takes under two minutes on CI. A file with browser tests is
# also dealt into a browser group: its other group leaves the marked tests out.
plan=$(find tests -name 'test_*.py' -o -name '*_test.py' | sort | awk '
  function deal(set, groups) {print set (dealt[set]++ % groups + 1), $0}
  function drives_a_browser(file,  line, found) {
    while ((getline line < file) > 0) if (line ~ /mark\.browser/) found = 1
    close(file)
    return found
  }
  drives_a_browser($0) {deal("browser", 3)}
  /^tests\/squads\/.*daemon/ {deal("daemon", 4); next}
  /^tests\/squads\// {deal("squads", 3); next}
  /^tests\/boot\// {deal("boot", 2); next}
  /^tests\/(web|agent)\// {print "web", $0; next}
  /^tests\/.*\// {deal("rest", 3); next}
  {print "top", $0}') || exit 1
groups=$(printf '%s\n' ruff format mypy; cut -d' ' -f1 <<< "$plan" | sort -u)
for name in "$@"; do
  [ "$name" = browser ] || grep -qxF -e "$name" <<< "$groups" || {
    usage
    echo "no group \"$name\"; there are: ${groups//$'\n'/ } browser" >&2
    exit 2
  }
done
# shellcheck disable=SC2086 # group names have no spaces
[ $# -gt 0 ] || set -- $groups

base=${TMPDIR:-/tmp}
base=${base%/}

drop_groups() {  # the group folders in a run folder; its logs stay
  local dir
  for dir in "${1:?}"/*/; do
    dir=${dir%/}
    [ -d "$dir" ] && [ ! -L "$dir" ] || continue
    chmod -R u+rwX "$dir" 2>/dev/null
    rm -rf "$dir"
  done
}

# Where a pid means something: the machine, and on Linux the pid namespace.
here="$(uname -n) $(readlink /proc/self/ns/pid 2>/dev/null)"

# A run folder names its script in "running" from its start until its cleanup, so
# one that still does and whose script is gone was killed. It is left alone when it
# is another user's, was marked in another pid namespace, or a pytest it started
# lives on (--basetemp names the folder). A folder with no marker is never touched.
clear_killed_runs() {
  local dir pid where commands
  for dir in "$base"/chief-check.*; do
    [ -d "$dir" ] && [ ! -L "$dir" ] && [ -O "$dir" ] || continue
    { read -r pid && IFS= read -r where; } 2>/dev/null < "$dir/running" || continue
    case $pid in ''|*[!0-9]*) continue ;; esac
    [ "$where" = "$here" ] || continue
    ! kill -0 "$pid" 2>/dev/null || continue
    commands=$(ps -A -ww -o args=) || return
    case $commands in *"/${dir##*/}/"*) continue ;; esac
    drop_groups "$dir"
    rm -f "$dir/running"
  done
}
clear_killed_runs

# Each pytest run and the probe write a lot of small files; refuse to start when
# the filesystem is nearly out of inodes. Filesystems that report no inode counts
# (btrfs) are skipped.
df -i "$base" | awk 'NR==1 {for (i = 1; i <= NF; i++) {h = tolower($i); if (h == "iused") u = i; if (h == "ifree") f = i}}
  NR > 1 && u && f && $u + $f > 0 && $f < 150000 {print "too few free files under " $NF ": " $f; bad = 1}
  END {exit bad}' >&2 || exit 1

out=$(mktemp -d "$base/chief-check.XXXXXX") || exit 1
printf '%s\n' "$$" "$here" > "$out/running"

descendants() {  # every process below this script, including ones in new sessions
  ps -A -o pid= -o ppid= | awk -v root="$$" '
    {parent[$1] = $2}
    END {
      seen[root] = 1
      do {
        found = 0
        for (p in parent)
          if (!(p in seen) && (parent[p] in seen)) {seen[p] = 1; found = 1; print p}
      } while (found)
    }'
}

stop_tests() {  # freeze the whole tree first, so nothing forks or is reparented mid-kill
  local pid found=1 stopped=
  while [ -n "$found" ]; do
    found=
    for pid in $(descendants); do
      case " $stopped " in *" $pid "*) continue ;; esac
      if kill -STOP "$pid" 2>/dev/null; then stopped="$stopped $pid"; found=1; fi
    done
  done
  # shellcheck disable=SC2086 # the pids are numbers
  [ -z "$stopped" ] || kill -KILL $stopped 2>/dev/null
  wait 2>/dev/null
}

cleanup() {  # must not exit: the script's own status has to survive
  trap '' INT TERM HUP
  stop_tests
  drop_groups "$out"
  rm -f "$out/running"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

names=()
start() {  # name, command...
  local name=$1
  shift
  # Background jobs of a non-interactive shell ignore SIGINT, so Ctrl-C reaches
  # only this script, whose trap stops the tree.
  while [ "$(jobs -rp | wc -l)" -ge "$slots" ]; do sleep 0.2; done
  names+=("$name")
  : > "$out/$name.log"
  (
    export TMPDIR="$out/$name"
    mkdir -m 700 "$TMPDIR" || exit 1
    "$@" > "$out/$name.log" 2>&1
    status=$?
    [ "$status" -ne 0 ] || : > "$out/$name.ok"
    echo "$name exit $status: $(tail -n 1 "$out/$name.log")"
    rm -rf "$TMPDIR"
  ) &
}

export CHIEF_REQUIRE_SANDBOX=1
export TMPDIR="$out/probe"
mkdir -m 700 "$TMPDIR"

# Runs first, so it also syncs the virtualenv once before the groups start. It
# launches the browser the way the browser fixture does: the headless shell
# matters, so checking the executable path would be wrong.
uv run python -c '
import sys
from playwright.sync_api import Error, sync_playwright
try:
    with sync_playwright() as p:
        p.chromium.launch().close()
except Error as error:
    sys.exit(3 if "Executable doesn'\''t exist" in str(error) else 1)
' > "$out/probe.log" 2>&1
probe=$?

note=
for name in "$@"; do
  pytest=(uv run pytest -q --basetemp="$out/$name/p")
  case $name in
    ruff) start ruff uv run ruff check . ;;
    format) start format uv run ruff format --check . ;;
    mypy) start mypy uv run mypy . ;;
    *)
      files=()
      # A probe failure other than "no browser" does not skip, so it fails the check.
      if [[ $name == browser* ]]; then
        if [ "$probe" -eq 3 ] && [ -z "${CHIEF_REQUIRE_BROWSER:-}" ]; then
          echo "$name: skipped, no browser installed (uv run playwright install chromium)"
          note="; browser tests skipped: no browser installed"
          continue
        fi
        files=(-m browser)
      fi
      # "browser" itself is not in the plan: with no file it runs every browser test.
      while read -r group file; do
        [ "$group" != "$name" ] || files+=("$file")
      done <<< "$plan"
      start "$name" "${pytest[@]}" "${files[@]}" ;;
  esac
done

show_death() {  # the end of a pytest log that has no summary, as it says nothing else
  case $1 in ruff|format|mypy) return ;; esac
  ! grep -qE '^([0-9]+ [a-z]+|no tests ran).* in [0-9.]+s' "$out/$1.log" || return
  echo "$1 died without a test summary; the end of its log:"
  tail -n 20 "$out/$1.log"
  echo  # what died mid-line left no newline
}

wait
failed=
for name in "${names[@]}"; do
  if [ ! -e "$out/$name.ok" ]; then
    failed="$failed $name"
    echo "failed: $name, see $out/$name.log"
    show_death "$name"
  fi
done
grep -hE '^(FAILED|ERROR) [^ ]' "$out"/*.log
echo "logs: $out"
if [ -z "$failed" ]; then
  echo "check passed$note"
else
  echo "check FAILED:$failed$note"
fi
[ -z "$failed" ]
