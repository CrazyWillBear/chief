#!/usr/bin/env bash
# chief bootstrap — the curl|bash one-liner (#154).
#
# Takes a fresh Mac or Debian-family Linux machine to chatting with chief in the
# browser: installs the prerequisites (Homebrew-first on macOS, apt on Linux),
# clones the repo to a standard location at the latest tagged release, and hands
# off to install.sh (chief's own account, wizard, autostart service, launch).
# Re-runs are idempotent: an existing clone is updated, never destroyed.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Wilcus-Industries/chief/main/bootstrap.sh | bash
#   curl -fsSL .../bootstrap.sh | bash -s -- [flags]
#
#   --dir DIR          install location (default: /opt/chief, which chief's
#                      own account can read)
#   --ref TAG          install a specific tag instead of the latest release
#   --no-service       skip the autostart service
#   --no-launch        do not start the daemon / open the browser at the end
#   --non-interactive  no prompts, Linux only (env: CHIEF_OWNER_PASSWORD,
#                      CHIEF_OPENROUTER_KEY, CHIEF_BUDGET_CAP). Needs root, or
#                      sudo without a password, to create chief's account.
#
# Model auth is required to chat: an OpenRouter API key
# (https://openrouter.ai/settings/keys). The wizard walks you through it.

set -euo pipefail

CHIEF_REPO_URL="${CHIEF_REPO_URL:-https://github.com/Wilcus-Industries/chief.git}"
# Parameterized so tests can point OS detection at a fixture file.
CHIEF_OS_RELEASE="${CHIEF_OS_RELEASE:-/etc/os-release}"

say()  { printf '\033[1m==> %s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
miss() { printf '  \033[33m✗\033[0m %s\n' "$*"; }
fail() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() { sed -n '2,/^$/p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; }

detect_os() {
  case "$(uname -s)" in
    Darwin) echo darwin ;;
    Linux)
      if [ -r "$CHIEF_OS_RELEASE" ] \
        && grep -Eq '^(ID="?(debian|ubuntu)"?$|ID_LIKE=.*debian)' \
          "$CHIEF_OS_RELEASE"; then
        echo debian
      else
        echo linux-other
      fi
      ;;
    *) echo unsupported ;;
  esac
}

APT_UPDATED=0
apt_run() {
  if [ "$(id -u)" = 0 ]; then
    apt-get "$@"
  else
    sudo apt-get "$@"
  fi
}
apt_install() {
  if [ "$APT_UPDATED" = 0 ]; then
    apt_run update -y
    APT_UPDATED=1
  fi
  apt_run install -y "$@"
}

ensure_brew() {
  if have brew; then
    ok "homebrew"
    return
  fi
  say "installing Homebrew"
  NONINTERACTIVE=1 /bin/bash -c \
    "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  local prefix
  for prefix in /opt/homebrew /usr/local; do
    if [ -x "$prefix/bin/brew" ]; then
      eval "$("$prefix/bin/brew" shellenv)"
      break
    fi
  done
  have brew || fail "Homebrew did not land on PATH — open a new terminal and re-run"
  ok "homebrew"
}

# Creating chief's account needs it; a bare Debian run as root has none.
ensure_sudo() {
  local os="$1"
  if have sudo; then
    ok "sudo"
    return
  fi
  case "$os" in
    debian)
      [ "$(id -u)" = 0 ] || fail "sudo is required — install it as root and re-run"
      apt_install sudo
      ;;
    *) fail "sudo is required — install it and re-run" ;;
  esac
  ok "sudo"
}

ensure_git() {
  local os="$1"
  if have git; then
    ok "git"
    return
  fi
  case "$os" in
    darwin) brew install git ;;
    debian) apt_install git ca-certificates ;;
    *) fail "git is required — install it and re-run (https://git-scm.com)" ;;
  esac
  ok "git"
}

# The shell sandbox (src/chief/tools/shell/sandbox.py): macOS ships sandbox-exec;
# Linux needs bubblewrap. Missing, chief still runs, its shell unsandboxed.
ensure_bwrap() {
  local os="$1"
  case "$os" in
    darwin) return ;;
  esac
  if have bwrap; then
    ok "bubblewrap"
    return
  fi
  case "$os" in
    debian) apt_install bubblewrap && ok "bubblewrap" ;;
    *) miss "bubblewrap not found — install it, or chief's shell runs unsandboxed" ;;
  esac
}

ensure_uv() {
  local os="$1"
  if have uv; then
    ok "uv"
    return
  fi
  case "$os" in
    darwin) brew install uv ;;
    *)
      curl -LsSf https://astral.sh/uv/install.sh | sh
      export PATH="$HOME/.local/bin:$PATH"
      ;;
  esac
  have uv || fail "uv install failed (https://docs.astral.sh/uv/)"
  ok "uv"
}

# shellcheck disable=SC2012  # stat has no spelling both macOS and Linux take
owner_of() { ls -ld "$1" | awk '{print $3}'; }

# Run git as whoever owns the clone: chief, once it is installed.
repo_git() {
  local dir="$1" owner
  shift
  owner="$(owner_of "$dir")"
  if [ "$owner" = "$(id -un)" ]; then
    git -C "$dir" "$@"
  else
    sudo -H -u "$owner" git -C "$dir" "$@"
  fi
}

# A clone left without an account of its own is not picked up again: chief's was
# deleted, or an install stopped halfway.
set_aside() {
  local dir="$1" owner aside
  [ -e "$dir/.git" ] || return 0
  owner="$(owner_of "$dir")"
  if [ "$owner" != root ] && id "$owner" >/dev/null 2>&1; then return 0; fi
  aside="$dir.old-$(date +%Y%m%d-%H%M%S)"
  sudo mv "$dir" "$aside"
  miss "$dir was left by an earlier install: moved to $aside, delete it when you like"
}

# Clone (or update) the repo. Fresh clones pin to a release tag on a real
# branch — `chief update` fast-forwards the current branch, so a detached HEAD
# would leave nothing for it to move. Never destroys
# local state: a dirty tree is left alone, an existing branch checkout stays
# put (`chief update` moves it forward), and a legacy detached HEAD is
# adopted onto `main` in place without moving the working tree.
fetch_repo() {
  local dir="$1" ref="${2:-}" fresh=""
  set_aside "$dir"
  if [ -d "$dir/.git" ]; then
    say "existing install found at $dir — updating"
    repo_git "$dir" fetch --tags --force origin
  else
    say "cloning chief to $dir"
    # Yours until install.sh hands it to chief.
    mkdir -p "$dir" 2>/dev/null \
      || sudo install -d -m 0755 -o "$(id -un)" "$dir"
    git clone "$CHIEF_REPO_URL" "$dir"
    fresh=1
  fi
  local tag="$ref"
  if [ -z "$tag" ]; then
    tag="$(repo_git "$dir" tag --sort=-v:refname | head -n1)"
  fi
  if [ -n "$(repo_git "$dir" status --porcelain)" ]; then
    miss "local changes in $dir — leaving the current checkout as-is"
  elif [ -n "$fresh" ] && [ -n "$tag" ]; then
    repo_git "$dir" checkout --quiet -B main "$tag"
    ok "at release $tag (on branch main)"
  elif [ -n "$fresh" ]; then
    miss "no release tags yet — using the default branch tip"
  elif ! repo_git "$dir" symbolic-ref -q HEAD >/dev/null; then
    repo_git "$dir" checkout --quiet -B main
    ok "detached HEAD adopted onto branch main — 'chief update' moves it forward"
  else
    ok "existing checkout kept — 'chief update' moves it forward"
  fi
}

main() {
  local install_flags="" ref=""
  local dir="${CHIEF_DIR:-/opt/chief}"
  while [ $# -gt 0 ]; do
    case "$1" in
      --dir) dir="$2"; shift ;;
      --ref) ref="$2"; shift ;;
      --no-service|--no-launch|--non-interactive)
        install_flags="$install_flags $1"
        ;;
      --single-user)
        fail "--single-user is gone: chief always runs as its own account. Leave the flag out"
        ;;
      -h|--help) usage; exit 0 ;;
      *) fail "unknown flag: $1 (try --help)" ;;
    esac
    shift
  done

  say "chief — one-line install"
  echo "  to chat you will need an OpenRouter API key"
  echo "  (https://openrouter.ai/settings/keys). The wizard walks you through it."

  local os
  os="$(detect_os)"
  case "$os" in
    unsupported)
      fail "unsupported OS ($(uname -s)) — chief installs on macOS and Debian-family Linux"
      ;;
    linux-other)
      miss "non-Debian Linux — best effort: git, uv and bubblewrap must already be installed"
      ;;
    darwin) ensure_brew ;;
  esac

  ensure_sudo "$os"
  ensure_git "$os"
  ensure_uv "$os"
  ensure_bwrap "$os"
  fetch_repo "$dir" "$ref"

  say "handing off to install.sh"
  cd "$dir"
  # deliberate word-splitting of the flag string
  # shellcheck disable=SC2086
  exec bash ./install.sh $install_flags
}

# Run main unless this file is being sourced (tests source it to reach the
# functions). Under `curl | bash` BASH_SOURCE is empty, so main runs there too.
if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
