#!/usr/bin/env bash
# Deterministic install for the screening package: copy its skill verbatim.
# Screening is prompt policy, not code — there is nothing else to do here.
# Interactive steps (read the skill once after install) stay in INSTALL.md.
#
# The done-check gates the restart, but config.yaml is outside git — a bad
# config write is NOT rolled back (the pre-restart config gate is the only
# protection).
#
# Sources come from this script's own dir; everything is written under the
# cwd, the instance dir (~/.chief).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# The cwd is not a uv project: point every uv call below at chief's checkout.
export UV_PROJECT="$here/../.."

src="$here/skills/screening"
dst="skills/screening"
mkdir -p "$dst"
cp "$src/SKILL.md" "$dst/SKILL.md"

# Record the install in the registry so discovery and the hooks loader see
# it — the one bookkeeping step that must never be left to hand-editing.
uv run python -m chief.registry_apply screening --source bundled
