#!/usr/bin/env bash
# chief installer — host-native.
#
# Chief always runs as its own account on this machine, never as you. This
# script checks prerequisites, gives chief that account (asking what chief will
# use and which of your directories it may reach), then sets chief up inside
# it: Python deps, the first-run wizard (web password, OpenRouter API key,
# monthly budget cap), the `chief` command and the autostart service. It ends
# with chief running and the web UI open. On a Mac whose chief uses iMessage or
# a browser, that takes one login as chief first, which it walks you through.
# There are no migrations — the daemon creates its schema at boot. Everything
# beyond core (channels, Google, memory, …) installs later as packages, from
# inside the chat. Normally invoked by bootstrap.sh (the curl|bash one-liner);
# running it from a clone works too, if chief's account can read the clone.
# Re-runs are safe: the account, secrets and data are kept. macOS (bash 3.2) and
# Linux compatible.
#
# Usage:
#   ./install.sh [--no-service] [--no-launch] [--non-interactive]
#
#   --no-service       skip the autostart service (launchd / systemd)
#   --no-launch        do not start the daemon or open the browser at the end
#   --non-interactive  no prompts, Linux only (env: CHIEF_OWNER_PASSWORD,
#                      CHIEF_OPENROUTER_KEY, CHIEF_BUDGET_CAP). Needs root, or
#                      sudo without a password, to create chief's account.

set -euo pipefail

REPO_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$REPO_DIR"

# Its print functions; sourced, it does nothing by itself.
. ./bootstrap.sh
# sudo passes TERM on to chief's side of the install, but not NO_COLOR.
[ -z "${NO_COLOR:-}" ] || export TERM=dumb

NO_SERVICE=0
NO_LAUNCH=0
NON_INTERACTIVE=0
for arg in "$@"; do
  case "$arg" in
    --no-service) NO_SERVICE=1 ;;
    --no-launch) NO_LAUNCH=1 ;;
    --non-interactive) NON_INTERACTIVE=1 ;;
    --single-user)
      fail "--single-user is gone: chief always runs as its own account. Leave the flag out"
      ;;
    -h|--help)
      sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "unknown flag: $arg (try --help)" >&2; exit 2 ;;
  esac
done
# Opened, not tested with -r: without a terminal the file is there but dead.
if ! { : < /dev/tty; } 2>/dev/null; then
  NON_INTERACTIVE=1
fi

# ---- prerequisites -----------------------------------------------------------
trap 'stopped $?' EXIT
BEGUN="${CHIEF_INSTALL_BEGUN:-}"
if [ -z "$BEGUN" ]; then
  intro
  part 1 "This computer"
fi
for tool in git uv sudo; do
  command -v "$tool" >/dev/null 2>&1 \
    || fail "$tool is required: bootstrap.sh (the curl one-liner) installs it"
  [ -n "$BEGUN" ] || ok "$tool"
done
UV_BIN="$(command -v uv)"
if [ "$NON_INTERACTIVE" = 1 ]; then
  [ "$(uname -s)" != Darwin ] \
    || fail "setting chief up on a Mac needs your answers and your password: run this in a terminal, without --non-interactive"
  sudo -n true 2>/dev/null \
    || fail "the installer needs sudo to create chief's account, and sudo wants a password: run this in a terminal, or as root"
fi

# ---- chief's account ---------------------------------------------------------
# These steps run as you, for your sudo, in an environment of your own: chief's
# (.venv in the checkout) is built further down, by chief.
part 2 "Chief's own account"
export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/chief/venv"
as_you() { "$UV_BIN" run --frozen --quiet python -m chief.install "$@"; }

REPORT=$(mktemp "${TMPDIR:-/tmp}/chief-account.XXXXXX")
trap 'stopped $?; rm -f "$REPORT"' EXIT
note "Getting the questions ready. The first time this takes a moment."
if [ "$NON_INTERACTIVE" = 1 ]; then
  as_you account --non-interactive --report "$REPORT"
else
  as_you account --report "$REPORT" < /dev/tty
fi
fact() { sed -n "s/^$1=//p" "$REPORT"; }
CHIEF_USER=$(fact user)
DESKTOP=$(fact desktop)
IMESSAGE=$(fact imessage)
ok "Chief runs as the account $CHIEF_USER"

# Chief needs a uv it can reach that isn't in somebody's home directory. On Linux it
# also has to be root's: chief won't update itself with one another account could change.
uv_file=$(readlink -f "$UV_BIN")
if case "$(uname -s):$uv_file" in
     Linux:/usr/*) false ;;
     Linux:*|Darwin:/Users/*|Darwin:"$HOME"/*) true ;;
     *) false ;;
   esac \
  || ! sudo -u "$CHIEF_USER" test -x "$UV_BIN"; then
  sudo mkdir -p /usr/local/bin
  [ "$uv_file" = /usr/local/bin/uv ] || sudo rm -f /usr/local/bin/uv
  [ "$uv_file" = /usr/local/bin/uv ] || sudo install -m 0755 "$uv_file" /usr/local/bin/uv
  UV_BIN=/usr/local/bin/uv
fi
sudo -u "$CHIEF_USER" test -r "$REPO_DIR/pyproject.toml" \
  || fail "$CHIEF_USER can't read $REPO_DIR: move it out of your home directory (the one-liner uses /opt/chief) and run this again"

# ---- chief's side ------------------------------------------------------------
part 3 "Chief's home"
# chmod, not a umask: a default ACL on the home directory overrides a umask.
# shellcheck disable=SC2016  # chief's shell expands $HOME, not this one
sudo -H -u "$CHIEF_USER" sh -c 'mkdir -p "$HOME/.chief" && chmod 700 "$HOME/.chief" \
  && mkdir -p "$HOME/.chief/data" "$HOME/.chief/secrets" \
  && chmod 700 "$HOME/.chief/data" "$HOME/.chief/secrets"'
ok "~$CHIEF_USER/.chief, for its settings, data and secrets"

note "Installing the Python packages chief needs:"
on 2
sudo -H -u "$CHIEF_USER" "$UV_BIN" sync --frozen
off
ok "Python packages"

as_chief() { sudo -H -u "$CHIEF_USER" "$UV_BIN" run --frozen python -m chief.install "$@"; }
part 4 "Your settings"
# Answers given in the environment go in on stdin: sudo writes the variables it is
# asked to keep into the system log, passwords and all.
given=$(env | grep -E '^CHIEF_(OWNER_PASSWORD|OPENROUTER_KEY|TYPESAFE_KEY|BUDGET_CAP|UPDATE_SCHEDULE)=' || true)
if [ -n "$given" ] || [ "$NON_INTERACTIVE" = 1 ]; then
  printf '%s\n' "$given" | as_chief wizard --non-interactive --env-stdin
fi
[ "$NON_INTERACTIVE" = 1 ] || as_chief wizard < /dev/tty

# ---- the chief command -------------------------------------------------------
part 5 "Start chief"
LAUNCHER=/usr/local/bin/chief
sudo mkdir -p /usr/local/bin
{
  echo '#!/bin/bash'
  printf '%s=%q\n' CHIEF_USER "$CHIEF_USER" REPO_DIR "$REPO_DIR" UV_BIN "$UV_BIN" \
    MAC_JOB /Library/LaunchDaemons/com.chief.daemon.plist
  cat src/chief/install/command.sh
} | sudo tee "$LAUNCHER" >/dev/null
sudo chmod 0755 "$LAUNCHER"
ok "the chief command, in $LAUNCHER"

# ---- autostart service -------------------------------------------------------
if [ "$NO_SERVICE" = 1 ]; then
  miss "no autostart service, as you asked (--no-service)"
else
  note "Making chief start with this computer:"
  # bash 3.2 takes an empty array for an unset one, so the flags are words.
  flags=""
  [ "$DESKTOP" = no ] || flags="$flags --desktop"
  [ "$NO_LAUNCH" = 0 ] || flags="$flags --no-start"
  # shellcheck disable=SC2086  # split on purpose
  as_you service-install --launcher "$LAUNCHER" $flags
fi

# ---- launch ------------------------------------------------------------------
# A first desktop login can't be scripted: open it, and say what to do in it.
first_login() {
  if [ "$IMESSAGE" = yes ]; then
    title "Let chief read its messages"
    say "From your own desktop, not chief's: in System Settings > Privacy & Security > Full Disk Access, add /bin/bash (press Cmd-Shift-G in the file window to type it). That counts for every account on this Mac."
  fi
  title "Open $CHIEF_USER's desktop, for iMessage and the browser"
  say "Chief runs already, at $(as_chief web-url), but without those two. You can stop here (Ctrl-C) and do this later."
  say "A Screen Sharing window opens to this same Mac. In it:"
  item 1 "Type $CHIEF_USER's password, tick \"Remember password\" and click Sign In."
  item 2 "Choose \"Log in as yourself: $CHIEF_USER\" (not \"Ask for permission\") and click Connect."
  item 3 "The first time, skip the setup questions macOS asks a new account."
  if [ "$IMESSAGE" = yes ]; then
    item 4 "The first time, open Messages and sign in with chief's own Apple ID."
  fi
  say "When macOS asks whether bash or uv may do something, allow it. Chief then moves there by itself. Close the window, but don't log out in it."
  note "After a restart the window opens when you log in, and only step 2 is left. More: docs/OPERATIONS.md, \"Chief's desktop, on a Mac\""
  note "https://github.com/CrazyWillBear/chief/blob/main/docs/OPERATIONS.md"
  # Loading them opens the window. They load at every login of yours from now on.
  local domain job
  domain="gui/$(id -u)"
  for job in com.chief.relay com.chief.window; do
    launchctl bootout "$domain/$job" 2>/dev/null || true
    launchctl bootstrap "$domain" "$HOME/Library/LaunchAgents/$job.plist" || {
      miss "the window can't open from here: log in to this Mac's desktop as yourself"
      break
    }
  done
}

# Chief moving there proves that its desktop is open, and not a view of yours.
await_desktop() {
  local answer
  answer=$(as_chief await-health --desktop --timeout 300) && { echo "$answer"; return; }
  say "Still waiting for chief's desktop. If macOS is asking its setup questions there, go on with them. If the window shows your own desktop, or is gone, open it again:"
  echo "    launchctl kickstart gui/$(id -u)/com.chief.window"
  as_chief await-health --desktop --timeout 3300
}

open_url() {
  # By system, not by name: some Linux machines have an `open` for the terminal.
  if [ "$(uname -s)" = Darwin ]; then
    open "$1" && return
  elif [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$1" >/dev/null 2>&1 && return
  fi
  say "Open $1 in your browser."
}

state=down
if [ "$NO_LAUNCH" = 1 ]; then
  state=unstarted
  miss "not started, as you asked (--no-launch)"
else
  if [ "$NO_SERVICE" = 1 ]; then
    note "Starting chief in the background, without a service."
    # shellcheck disable=SC2016  # chief's shell expands $HOME, not this one
    sudo -H -u "$CHIEF_USER" sh -c \
      'log="$HOME/.chief/data/chief.log"; [ ! -L "$log" ] || rm -f "$log"
       exec nohup "$0" run >> "$log" 2>&1' "$LAUNCHER" < /dev/null &
  fi
  note "Waiting for chief's web page:"
  if as_chief await-health --timeout 120; then
    if [ "$NO_SERVICE" = 0 ] && [ "$DESKTOP" = yes ] \
      && ! sudo launchctl print "gui/$(id -u "$CHIEF_USER")" >/dev/null 2>&1; then
      first_login
      await_desktop || miss "chief's desktop is not open yet: \`chief status\` says what to do"
    fi
    state=up
    url=$(as_chief web-url) || true
    open_url "$url"
  fi
fi

# ---- summary -----------------------------------------------------------------
printf '\n\n'
rule
case "$state" in
  up)
    title "$TICK Done. Chief is running."
    echo "  Chat with it:  $url"
    say "In the first chat it introduces itself and asks how you'd like it to be, and offers packages: iMessage on a Mac, Google, memory."
    ;;
  unstarted)
    title "$TICK Done. Chief is installed. It was not started (--no-launch)."
    echo "  Start it:      chief start  (without the service: chief run)"
    ;;
  down)
    title "Chief is installed, but its web page did not come up."
    echo "  See why:       ~$CHIEF_USER/.chief/data/chief.log  (or: sudo journalctl -u chief)"
    echo "  Try again:     chief stop, then chief start"
    ;;
esac
echo
echo "  Look after it: chief status | stop | start | update | uninstall"
echo "  Its files:     ~$CHIEF_USER/.chief  (settings, data and secrets)"
echo
