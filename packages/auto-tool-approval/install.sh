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

# The judge is a core classifier, so its definition lives in classifiers/.
# Never overwrite: the owner tunes this prompt in place, and a re-install must
# not silently revert their edits.
mkdir -p classifiers
if [ ! -f classifiers/tool-approval.md ]; then
  cp "$here/classifiers/tool-approval.md" \
    classifiers/tool-approval.md
fi

uv run python -m chief.registry_apply auto-tool-approval --source bundled
