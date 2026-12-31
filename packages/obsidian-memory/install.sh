#!/usr/bin/env bash
# Deterministic install for obsidian-memory: copy the skill verbatim and write
# the obsidian_memory config block and the two MCP servers. The interactive/customizable parts (vault
# mode, sync choice, layout, index scope, read-only vs writable paths) and the
# Python-dependency step that pulls in the vector stack are NOT here — the
# agent does them from INSTALL.md.
#
# Parameters (env):
#   VAULT_PATH      absolute path to the Obsidian vault directory (required)
#   WRITABLE_PATHS  comma-separated, vault-relative dirs the agent may write to
#                   (optional; empty = read-only recall, capability follows this)
#   GATE_MODEL      model that answers the relevance gate classifier, chosen at
#                   the install interview (optional; unset = the same model as
#                   the other classifiers). Saved in config.yaml, so the
#                   classifier's file keeps getting updates.
#
# config.yaml is outside git and nothing rolls a write back: `restart` refusing
# a config that fails to load is the only protection.
#
# Sources come from this script's own dir; everything is written under the
# cwd, the instance dir (~/.chief).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# The cwd is not a uv project: point every uv call below at chief's checkout.
export UV_PROJECT="$here/../.."

# Fail loud, first, if this Python cannot run the vector half of the index.
# Recall is one SQLite file holding both halves, and the vector half is a
# loadable extension — but `enable_load_extension` is compiled out of some
# Python builds, and there is deliberately no runtime fallback. Better to stop
# here naming the interpreter than to install a package whose every search
# raises. FTS5 is checked the same way; normally built in, but not always.
if ! uv run python - <<'PY'
import sqlite3
import sys

conn = sqlite3.connect(":memory:")
try:
    conn.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
except sqlite3.OperationalError as exc:
    sys.exit(f"{sys.executable}: sqlite3 built without FTS5: {exc}")
if not hasattr(conn, "enable_load_extension"):
    sys.exit(
        f"{sys.executable}: sqlite3 built without extension loading "
        "(enable_load_extension) — sqlite-vec cannot load"
    )
try:
    import sqlite_vec

    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.execute("select vec_version()").fetchone()
except Exception as exc:
    sys.exit(f"{sys.executable}: sqlite-vec failed to load: {exc}")
PY
then
  echo "obsidian-memory: aborting — the vector index cannot run on this" >&2
  echo "Python. Run 'uv sync' if the dependencies are not installed yet;" >&2
  echo "otherwise use a Python whose sqlite3 supports extension loading." >&2
  exit 1
fi

src="$here/skills/obsidian-memory"
dst="skills/obsidian-memory"
mkdir -p "$dst"
cp "$src/SKILL.md" "$dst/SKILL.md"

# The relevance gate is a core classifier, so its definition has to live in the
# classifiers dir, not the package. Never overwrite: the owner tunes this
# prompt in place, and a re-install must not silently revert their edits.
mkdir -p classifiers
if [ ! -f classifiers/memory-relevance.md ]; then
  cp "$here/classifiers/memory-relevance.md" \
    classifiers/memory-relevance.md
fi

: "${VAULT_PATH:?set VAULT_PATH to the Obsidian vault directory}"

# Build a YAML list of writable paths from the comma-separated input.
writable_yaml="["
if [ -n "${WRITABLE_PATHS:-}" ]; then
  IFS=',' read -ra parts <<<"$WRITABLE_PATHS"
  for path in "${parts[@]}"; do
    # Trim the ends only: a space inside a path is part of its name.
    path="${path#"${path%%[![:space:]]*}"}"
    path="${path%"${path##*[![:space:]]}"}"
    [ -n "$path" ] && writable_yaml+="\"$path\","
  done
fi
writable_yaml+="]"

if [ -n "${GATE_MODEL:-}" ]; then
  uv run python -m chief.config_apply \
    "classifiers.memory-relevance.model=$GATE_MODEL"
fi

uv run python -m chief.config_apply \
  "obsidian_memory.vault_paths=[\"$VAULT_PATH\"]" \
  "obsidian_memory.writable_paths=$writable_yaml"

# The package's two MCP servers. By path, so the daemon never takes the program from
# a PATH entry the shell can write. They start in the instance (cwd), where config.yaml
# and the index are. Writing a chat's own notes needs no card. Saving in
# the owner's vault asks. So does a search, but for the owner's own chats, which the
# package's hook clears: an approval here would hold in every chat.
uv run python - "$(cd "$here/../.." && pwd)/.venv/bin/chief-memory" <<'PY'
import sys

from chief.config import load_raw, merge_config

program = sys.argv[1]
approved = list((load_raw().get("gate") or {}).get("approved") or [])
if "mcp_chatnotes_write" not in approved:
    approved.append("mcp_chatnotes_write")
merge_config(
    {
        "mcp_servers": {
            "chatnotes": {
                "command": [program, "serve-chat-notes"],
                "cwd": ".",
                "session_context": True,
                "opt_in": True,
            },
            "vault": {
                "command": [program, "serve-vault"],
                "cwd": ".",
                "session_context": True,
            },
        },
        "gate": {"approved": approved},
    }
)
PY

# Record the install in the registry so discovery and the hooks loader see
# it — the one bookkeeping step that must never be left to hand-editing.
uv run python -m chief.registry_apply obsidian-memory --source bundled
