#!/usr/bin/env bash
# Deterministic install for auto-tool-approval: seed the classifier definition
# and record the install.
#
# Sources come from this script's own dir; everything is written under the
# cwd, the instance dir (~/.chief).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# The cwd is not a uv project: point every uv call below at chief's checkout.
export UV_PROJECT="$here/../.."

# The judge is a bundled package's classifier, so its definition lives in
# classifiers/. Copy only when missing: boot is the updater, replacing an
# unedited older copy and keeping an edited one, so a re-install must never
# revert the owner's edits.
mkdir -p classifiers
if [ ! -f classifiers/tool-approval.md ]; then
  cp "$here/classifiers/tool-approval.md" \
    classifiers/tool-approval.md
fi

uv run python -m chief.registry_apply auto-tool-approval --source bundled
