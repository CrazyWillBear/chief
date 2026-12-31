#!/usr/bin/env bash
# Run by orchestrate after each clean fold. The PR's CI run is the full check.
set -euo pipefail
exec "$(git rev-parse --show-toplevel)/scripts/check.sh" ruff format mypy
