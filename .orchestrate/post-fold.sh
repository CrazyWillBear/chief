#!/usr/bin/env bash
# Run by orchestrate after each clean fold: the repo's full check.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
uv run pytest -q
uv run ruff format --check .
uv run ruff check .
uv run mypy .
