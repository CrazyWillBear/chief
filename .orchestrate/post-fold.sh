#!/usr/bin/env bash
# Run by orchestrate after each clean fold: the repo's full check.
set -euo pipefail
exec "$(git rev-parse --show-toplevel)/scripts/check.sh"
