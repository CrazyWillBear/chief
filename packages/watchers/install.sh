#!/usr/bin/env bash
# Deterministic install for watchers: copy the skill + the three polling
# scripts and their shared watermark helper verbatim, and create the state
# dir. Schedules are NOT created here — the agent wires those per-watcher
# from the skill, on the owner's ask.
#
# Sources come from this script's own dir; everything is written under the
# cwd, the instance dir (~/.chief).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# The cwd is not a uv project: point every uv call below at chief's checkout.
export UV_PROJECT="$here/../.."

src="$here/skills/watchers"
dst="skills/watchers"
mkdir -p "$dst/scripts"
cp "$src/SKILL.md" "$dst/SKILL.md"
cp "$here/scripts/_watermark.py" \
  "$here/scripts/watch_rss.py" \
  "$here/scripts/watch_http_json.py" \
  "$here/scripts/watch_github.py" \
  "$dst/scripts/"

mkdir -p data/watcher-state

# Record the install in the registry so discovery and the hooks loader see
# it — the one bookkeeping step that must never be left to hand-editing.
uv run python -m chief.registry_apply watchers --source bundled
