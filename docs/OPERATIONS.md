# OPERATIONS — install, service, update

How chief gets onto a machine and how it moves forward. Host-native: no
containers; the database is made, and upgraded, at boot by the new tree's code.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/CrazyWillBear/chief/main/bootstrap.sh | bash
```

`bootstrap.sh` accepts `--dir DIR`, `--ref TAG`, `--no-service`, `--no-launch`,
`--non-interactive`, and does:

1. **Detect OS** — Darwin, or Linux with a debian-family `ID`/`ID_LIKE`. Anything
   else Linux gets a best-effort warning; anything else fails.
2. **Prereqs** — Homebrew (macOS), sudo, git, uv, bubblewrap (Linux).
3. **Fetch** — clone to `/opt/chief` (or `--dir`), checkout the newest tag or
   `--ref`. It is yours until the next step gives it to chief; a rerun runs git as
   its owner. **A dirty tree skips the checkout with a warning** and never destroys
   local state.
4. `exec bash ./install.sh`.

`install.sh` can be rerun any time, and does: prereq checks → **chief's own
account** → `uv sync`, the instance dir (`~/.chief` in chief's home, mode 0700)
and the wizard, all run as chief → the `chief` command → the service → start →
open the web UI. From a clone, run it directly to skip the bootstrap; chief's
account has to be able to read the clone, so not one in a private home directory.

The two scripts share the print functions in `bootstrap.sh`; `chief/install/look.py`
gives the questions the same look. Colour and wrapping are for a real terminal only
(`NO_COLOR` and `TERM=dumb` turn colour off), so a log keeps one message per line.

`--non-interactive` is for scripts, and Linux only. It asks nothing, takes the
defaults, and needs root or a sudo that wants no password; otherwise it stops and
says so. On a Mac it always stops: chief's account needs your answers there.

Answers given as `CHIEF_*` variables reach the wizard on its stdin, never through
sudo's environment: sudo writes the variables it keeps into the system log.

The Python version is pinned in `.python-version`, so a new machine doesn't pick one
the dependencies have no builds for yet.

### The `chief` command

`/usr/local/bin/chief` belongs to root (`install.sh` writes it from
`src/chief/install/command.sh`). It switches to chief's account through `sudo`, which
may ask for your password, and only then runs `launcher.sh` from the checkout, so a
new command arrives with `chief update`. `start` and `stop` ask systemd or launchd
directly. Only `uninstall` runs chief's code as you, for the sudo it needs, in a
Python environment of your own (`~/.cache/chief/venv`), since chief's is closed to
you. Every other command moves into the instance dir, so the relative paths
below are under it ([CONFIG.md](./CONFIG.md#on-disk-layout)).

### The wizard

Three idempotent steps, each reporting `set` / `kept` / `skipped`:

- **Password** — keeps an existing `secrets/web_password`, else `CHIEF_OWNER_PASSWORD`
  (min 8 chars), else prompts with confirmation. Non-interactive with no env
  means **the web UI stays locked** — fail closed.
- **API key** — keeps an existing key or `OPENROUTER_API_KEY`, else
  `CHIEF_OPENROUTER_KEY`, else prompts. Every candidate is validated with one real
  `GET /api/v1/key` call (10s timeout).
- **Budget** — regex-matches the `cap_usd:` line in `config.yaml` and **splices it
  back in place**, preserving comments. It is not a YAML rewrite. No match means
  skip; an existing value `> 0` is kept.

Re-run any time with `chief wizard`.

### Chief's own account

Chief always runs as its own system account, never as you, on both platforms.
There is no other kind of install. The installer asks:

- **Create** an account (default, named `chief`) or use an **existing** one. Not
  yours, not root, and not an admin or an account that sudo lets do anything:
  chief's shell tool would make that chief as good as root. The `docker`, `lxd`,
  `incus` and `libvirt` groups count as admin.
- **Will chief use a web browser?** If so it installs Google Chrome, and on Linux
  the virtual screen Chrome shows on (`xvfb`, `xauth`, Mesa). Chief can't install
  these itself. To add them later, run the installer again and say yes.
- **Will chief use iMessage?** (Mac only.) It needs its own Apple ID.
- **Which of your directories may chief read, and which may it change?** The default
  is none, and none is usually right.

Everything it would run is printed first, with what it makes less safe in plain
words, then run step by step, stopping at the first failure. Saying no ends the
install with nothing changed. `sudo` prompts on the **terminal**, not on stdin, which
is what lets this work through `curl … | bash`. Passwords never appear in an argv;
they go in on stdin. The plan is pure data in `install/account.py`, pinned in
`tests/install/test_account.py`.

What the plan covers: the account; a group with both of you in it, for the
directories you share; the sealed account record; the checkout, chief's to change
and everyone's to read; chief's git identity (git commits fail without one);
the directories you granted, with a check that chief can get to each (many homes are
closed to other accounts; it then says what to open). On Linux the account has no password, so nobody can log
in to it. A rerun keeps the account and skips what is done.

**A directory is refused**, naming the path at fault and the next step, when one
above it is someone else's or writable by others (sticky ones like `/tmp`
included), or when something inside it is: not yours, writable by others (`chmod
go-w` it), carrying a POSIX ACL (`setfacl -b` it — chmod cannot clear one), a
socket, pipe or device, unreadable to you, or a file with a hard link to a name
outside the tree. An earlier write grant to chief leaves directories others can
write, and granting such a tree again can never be checked safely, so run `chmod -R
go-w <dir>` first. When the hard-link rule fires, look before you copy: `find ~
-samefile <path>` shows the other name, and if you did not link it there, delete the
name inside the directory — a copy would hand chief the other file's contents.
Symlinks inside are fine: no step follows one. A tree of over 100,000 entries is
refused rather than walked. Grants may not overlap each other or chief's checkout.
macOS ACLs are not visible to the check (`ls -le` shows them), so remove any first.

**Chief refuses to boot** as any account but the recorded one, and as root or an
admin when there is no record. To work on chief's code, set `CHIEF_DEV=1` and run it
from a clone as yourself: chief can then do anything you can, so never use that for
real. The check runs after the update check, so a release that refuses by mistake is
still reverted.

### Moving over from a chief that ran as you

Before chief had its own account it ran as you, from `~/.chief`. The installer finds
that one's service, says it will stop it for good, and removes it and its `chief`
command (`~/.local/bin/chief`) once you agree; a scripted install stops instead. It
never touches `~/.chief`, so the new chief starts empty. To move the old one's files
over, after the install:

```
chief stop
sudo -H -u chief sh -c 'mv ~/.chief ~/.chief.new && mkdir -m 700 ~/.chief'
sudo tar -C ~/.chief -cf - . \
  | sudo -H -u chief sh -c 'tar -C ~/.chief -xf - && chmod 700 ~/.chief'
chief start
```

The files go in as chief's own. In its `config.yaml`, remove `imessage.mode: self`
if it is there: chief refuses to start with it. Chief then has its own Apple ID, so
its own Messages history. Delete `~/.chief` and `~chief/.chief.new` once you are happy.

### Chief's desktop, on a Mac

iMessage and a visible browser need a **real desktop session**, and nothing can open
one for another account from a script. So chief starts with the Mac, with no login, and
does everything but those two: the web page, schedules, monitors, other tools. Once its
desktop opens, chief moves there within seconds, and iMessage and the browser work.

Until then:

- a call to the browser fails with "Chief can't use a browser or iMessage until chief's
  desktop is logged in, at the Mac or over VNC", and `chief status` and the web sidebar
  say the same;
- texts people send to chief are read when its desktop opens;
- texts chief sends you are kept (`data/state/imessage_held.json`) and go out then, each
  with the time chief wrote it. One to a handle that is no longer yours is dropped. One
  that keeps failing is tried for a day, less and less often, and then shown in the web
  chat instead. So is one that Messages took but never confirmed: it may be out already,
  so it is not sent again;
- texts to anyone else are not kept: the send fails, and chief is told so.

**After a restart**, a power cut or a macOS update:

1. Log in to the Mac as yourself, at the Mac or over VNC. A window to chief's desktop
   opens by itself if that desktop isn't open.
2. Choose **Log in as yourself: "chief"**, not "Ask for permission", and click Connect.
   macOS asks this every time.
3. Close the window. Chief, iMessage and the browser keep working in the background.
   Don't log out in it: chief then goes on without those two.

**The first time**, the installer opens that window. Type chief's login password there
and tick "Remember password", so your own keychain keeps it. Then skip the setup
questions macOS asks a new account, sign in to Messages with chief's Apple ID, and
allow what macOS asks about. Chief moves there, and the installer opens the web UI. Give
`/bin/bash` Full Disk Access (iMessage needs it) from **your own** desktop: it counts
for every account, and your admin password then never goes into chief's desktop.

**If no window opens**, connect to the Mac over Screen Sharing from another computer and
log in as chief, or log in as chief on the Mac's own screen. `chief status` says whether
its desktop is open.

How the window works (`install/window.py`): Screen Sharing refuses the Mac's own address
("You cannot control your own screen"), but accepts another port. So two launchd jobs go
in *your* `~/Library/LaunchAgents`: `com.chief.relay` passes a port on 127.0.0.1 (5901,
or the next free one) on to Screen Sharing's, and `com.chief.window` opens the window at
your login. Both run only macOS's own programs, and macOS may tell you that "nc" and "sh"
can run in the background. If another program has the port, no window opens and a message
says so. To open the window yourself:
`launchctl kickstart gui/$(id -u)/com.chief.window`.

#### Automatic login instead

For a Mac nobody logs in to, answer yes when the installer asks whether macOS should log
chief in by itself. iMessage and the browser then come back alone after a restart, and:

- Its desktop is on the Mac's **own screen**, open to whoever sits there. Switch to your
  own account: chief keeps working behind it. Lock Screen does nothing on a desktop in
  the background, and chief behind a locked screen has not been tested.
- Its password is in `/etc/kcpassword`, scrambled but not encrypted, which only root can
  read. macOS refuses when it matches the account's Apple ID password, so the installer
  checks and asks again.
- Only one account can log in by itself. If another one does, the installer says that
  chief would take its place.
- **If the disk is encrypted (FileVault)**, somebody has to unlock it first: until
  then nothing on the Mac runs, and Screen Sharing can't reach it.
  - From another computer, `ssh` to the Mac and type your password (macOS 26 or
    later, with Remote Login on; see `man apple_ssh_and_filevault`). macOS then logs
    chief in. `sysadminctl -autologin status` says FileVault disables automatic
    login; it doesn't here.
  - On the Mac's own screen, pick chief, because macOS opens the desktop of whoever
    unlocks the disk. The installer gives chief the right to
    (`sysadminctl -secureTokenOn`, which asks for your password itself). This way has
    not been tested. If you unlocked it as yourself, the window opens as above.

Run the installer again to change the answer: a no ends automatic login and deletes the
stored password. Answering no to both the browser and iMessage, or uninstalling, also
removes the two jobs and chief's place on the Screen Sharing list. Screen Sharing itself
stays on, and so does a right to unlock the disk while chief's account exists.

### The boot check

A Mac chief has no iMessage and no browser without its desktop, and an OS update can turn
automatic login off without a word. So the state is reported rather than inferred from
missing texts. `read_posture()` (`install/posture.py`) probes the encryption
setting, the automatic-login setting and whether a GUI domain exists for the uid. A
closed desktop is a problem, and so is an open one chief isn't in, or Messages it can't read; missing automatic login is one only if the owner asked for
it, which the account record keeps (`auto_login=yes`). It surfaces in exactly two places, both required and neither a push
channel: `chief status`, and the web sidebar (polling `/posture` every 10s,
red when not `ok`).

## Commands

```
chief status     # service + web UI state
chief update     # switch to the newest release
chief check-updates  # is a newer core release out? (changes nothing)
chief start      # / stop
chief run        # foreground, instead of the service
chief cli        # chat with chief in the terminal
chief wizard     # re-run the first-run wizard
chief squad ...  # squads, as /squad in chat (list [--json], new, add, remove, delete)
chief session ...  # web sessions, as /session in chat (list [--json], new, delete, guard, unguard)
chief uninstall  # remove service + launcher; --purge-data removes data too
```

`squad` and `session` need the daemon running: they send their words to it over
its socket and print its reply. The words arrive exactly as typed, so spaces,
quotes, leading dashes and long messages are safe. `squad add <squad> <name>
--temporary --message <text>` adds a session that does that one job, reports to the
leader and is deleted a week later. A refusal or an unknown verb
prints its reason to stderr and exits 1; `list --json` prints only JSON; a daemon
that is down says `can't reach daemon` and exits 1.

`status` prints the service state, probes the web URL with a 2s health wait, then
the boot check: encryption, automatic login, session presence, and a one-line
posture verdict.

`uninstall` with `--purge-data` and no `--yes` prompts before deleting the
instance's `data/` and `secrets/`; without `--purge-data` it says both were kept. It
then asks about **chief's account** separately — `--remove-account` /
`--keep-account` are the non-interactive answers, and keeping is the default,
because its home holds the instance, its message store and its Apple ID's whole
conversation. Deleting the account ends its programs and deletes the
checkout in `/opt/chief` too, if it is that account's; the question says so. The
`chief` command goes last, so an uninstall that stopped halfway can be run again.

The question is only asked when the **sealed account record** names the account this
install set chief up with, created *or* existing, and that account still has the uid
the record holds. The record is in a root-owned directory chief cannot write:
`/Library/Application Support/chief/account` on macOS, `/var/lib/chief/account` on
Linux. The installer writes it as root right after the account exists, and a
successful removal deletes it last. Without a record (an install from before there
was one) uninstall leaves the account alone; run the installer again, choosing the
existing account, to seal one.

Uninstall believes the record only when it is a single-linked regular file owned by
root or by you, writable by nobody else, in a directory chain with no symlinks that
nobody else can write, and with a matching uid. It never removes root or the account
running the uninstall, and any name other than `chief` must be typed back — `--yes`
alone never removes a custom-named account. An existing account you gave chief is
removable the same way, so `--remove-account` then deletes a user that predates
chief, home and all.

## Waiting approvals: `/approvals`

In Main on the web page, `/approvals` shows every approval card still open, from
every chat, as the same card with its chat's name: answer it there or in its own
chat, and it closes in both. "Always" still saves for the card's own chat. The
cards are gone after a reload; send `/approvals` again.

Everywhere else it lists them, oldest first, with their age: answer a card in its
own thread (`yes N` / `no N`, or its buttons), or in Main. The card of a squad
member, or of a session with a proxy, says `(answer in <thread>)`, its leader's or
proxy's. A member's call still held for its leader is not listed: you are asked only if the leader
escalates it. A restart keeps each still-open card; the next boot tells the session
what became of it (approved, denied, or did not run). See SECURITY.md.

## One chat for many sessions: `/proxy`

`/proxy on` in a web chat makes your primary thread its proxy: its news and approval
cards reach you there, and you answer there. `/proxy <session>` picks another of your
chats, `/proxy off` goes back to direct, and `/proxy` alone shows the setting.
`/squad proxy <squad> [on|off|<session>]` does the same for a squad's leader, from
anywhere, and the web page has it in the chat's settings panel. You can still type in the
session itself. If you delete the proxy, its sessions go back to direct and you are
told.

## Instance history and `/rollback`

The instance dir is its own git repo, created at boot. Every turn that changes
it gets one commit, named after the thread and what changed; a boot commits
anything left outstanding as `boot: instance baseline`. Never tracked (listed in
its `.git/info/exclude`, which no turn or rollback restores): `secrets/`, databases,
sockets, logs, `data/audit.jsonl`, `data/state/`, the lock, caches, squad worktrees (`worktrees/`) and
the iMessage read cursor. Rollback never restores the cursor, even from an older commit
that tracked it: that would replay messages already handled. Nested git repos are
skipped too. The code checkout is never committed to this way. Only the daemon writes
the instance's `.git`: the shell can read its history but not commit there, and in a
chat that may read only its own messages not even that, since commits made before this
release quote some. Such a chat is listed only its own turns.

```
/rollback                  # list recent turns and their commits
/rollback <sha>            # the whole instance, to before that turn
/rollback <sha> <path>     # one file, to before that turn
```

chief has the same as the `rollback` tool, which needs no approval card. A
rollback first commits any outstanding edits and is itself a commit, so it can
be rolled back. It never restores what the shell can't change either
(`config.yaml`, gate lists, classifiers, packages); those are the owner's to
restore.

## Applying config without a restart: `reload`

The `reload` tool and `/reload` apply these from `config.yaml` while chief runs:

- `mcp_servers`, `gate.never`, `gate.approved`, `gate.always_ask`, `gate.always_scope`
- `typesafe.screen_tools` and `typesafe.screen_threshold`
- `budget`, `quiet_hours`, `compaction`, `squads`, `peers`,
  `subagents.idle_timeout_s` (not the rest of `subagents`)
- `shell.timeout_seconds`, `shell.output_limit`, `stream.channel_defaults`
- `update.schedule`
- `model_profiles`, `default_profile`
- `models` (every role, `temperature` and `default_effort` among them), `classifiers`,
  `provider_base_url`, `provider_backends`, `provider_aliases`. A raised threshold
  lets more through, and the card says so
- the OpenRouter key, the backends' keys, and `typesafe.api_key`, `base_url`,
  `model`, `usd_per_mtok` and `timeout_s`. A key is read from `secrets/` anew, so a
  changed file there counts; the daemon's environment only changes with a restart.

Every other key that differs from what runs is named as needing a restart, and left as
it is.

- **You are asked first**, with a card of exactly what changes: what each server runs
  or reaches (the names of its `env` and `headers` entries, never their values), its
  tools, each gate entry added or removed, and each other key as `key: old -> new`. A
  line that loosens something (a higher spending cap or none, a longer shell timeout,
  shorter quiet hours, and the like) says so, and one chief can't judge says to check it.
  A key only ever reads as `changed`. A new address or backend says chats (or screened
  text) are sent there, with the old and new address, their credentials masked; a
  backend's also says which key goes along, by where it is read from, as does removing
  the `default` backend. A removed alias names the chats set to it, and removing
  `models.downgrade` or the alias it names says turns over the budget are then
  refused. There is no "always" for this card.
  Only trying failed servers again needs none.
- **A running model call** (a classifier's, say) finishes on the old provider.
- **A removed alias** leaves the chats set to it on the default model until it is
  back, as after a restart (CONFIG.md, "A removed model").
- **The update schedule** is replaced only when `update.schedule` itself changed, so
  one chief retuned or deleted stays otherwise. Emptied, it is removed; with
  `update.autonomy: off` none is made.
- **A lowered cap on turns** (`squads.max_concurrent`, `squads.max_subagents`) can be
  passed for a moment by a turn that was already running.
- **All or nothing.** If `config.yaml` changed after the card, you are asked again. New
  and changed servers connect beside the old ones; if one can't start, nothing changes.
- **An error answer quotes no value** from `config.yaml`: it names the setting or
  server where known, else the kind of error, and the daemon log says why.
- **Not during boot.** While chief is still connecting its servers, a reload is refused.
- **Between turns.** It waits for running subagents (up to
  `subagents.restart_wait_s`), then holds new messages while running turns finish. A
  turn or call still going after 30 seconds stops the reload, not the turn. A restart
  asked meanwhile goes first.
- **Waiting cards** for a changed or removed server's tools, or for a tool now in
  `gate.never`, are withdrawn, and their chats are told.
- **These still need a restart:** a server that starts in the instance folder or in a
  folder of it the shell can write, or names in its command or `env` a place there not yet
  read-only to the shell
  (a failed one too), and a
  change to an entry that signs in (`auth: oauth`); adding or removing one is fine.

## The service

Chief's service is `chief.service` on Linux, a **system-level** systemd unit
(`/etc/systemd/system`) that runs as chief. On a Mac it is the launchd job
`com.chief.daemon`, system-level too (`/Library/LaunchDaemons`). If chief uses iMessage
or a browser, a second job with the same name is in chief's own login
(`~/Library/LaunchAgents` in its home) and starts when chief's desktop does ("Two jobs,
one chief" below). Running the installer again with other answers adds or removes it.
Each runs in the instance
dir and sets `CHIEF_HOME` to it, and an explicit `PATH` so chief can reach `uv`;
the launchd job names `data/chief.log` there in `CHIEF_LOG`, which the launcher opens
as chief, and the systemd one logs to `journalctl -u chief`. Only root may start or
stop them, which is why `chief start` and `chief stop` use sudo.

On macOS the plist runs the launcher as `/bin/bash <launcher> run`, not via its
`#!/usr/bin/env bash` shebang. Reading Messages' `chat.db` needs **Full Disk
Access**, which macOS attributes to the job's first binary. Grant it once to
`/bin/bash` (System Settings → Privacy & Security → Full Disk Access, ⌘⇧G).
Apple's bash keeps its path and signature across updates; Homebrew's bash (or
`uv`) gets a new Cellar path on every `brew upgrade` and silently loses the
grant at the next restart, leaving every iMessage poll failing with `unable to
open database file`.

launchd uses `KeepAlive={"SuccessfulExit": False}` — restart on crash, but let
`chief stop` actually stop it.

### Two jobs, one chief

`CHIEF_JOB` in each job's plist says which one it is: `boot` or `desktop`
(`chief/handover.py`). Whichever holds the lock `data/chief.lock` runs chief, and the
file names it. The other one waits as a small idle process, and logs a line every
minute once that wait should have ended.

- **The desktop opens:** its job starts, waits for the lock and says so
  (`data/state/desktop_waiting`). The running chief looks for that every 2 seconds,
  and then does an ordinary restart: turns get 30 seconds to end and send their answer,
  and a longer one is resumed. The restarted process asks launchd, sees the desktop's
  job running, and waits, so the lock is free for that one. The move comes after what a
  restart would cut for good: an update, or an approved call or scheduled command. One
  of those that starts while turns are ending puts the move off, and chief takes new
  messages meanwhile. Calls and commands put the move off for 10 minutes at most.
  Running subagents are waited for too, up to `subagents.restart_wait_s` (600
  seconds by default), and no new one starts during that wait. A wait that ends while
  a call or command runs is dropped and starts over, so the move can take 10 minutes
  plus twice `restart_wait_s` (30 minutes by default). An update still running, or a
  config chief could not start from, holds the move for as long as it lasts; the 10
  minutes start again after an update, and the owner is told of the config once.
  Closing the desktop during that wait drops it, unless a restart or update has joined it.
- **The desktop closes, or chief dies there:** the lock falls free, and the `boot` job
  takes over in a second or two, without iMessage and the browser.
- **After a wait** a job loads its code again, since an update may have replaced it. The
  lock is taken before the update check, so waiting is no failed boot of a release, and
  nothing is handed over before a new release has come up.
- **The desktop's job hangs before chief starts there:** `boot` leaves it the free lock
  for 20 seconds, then runs chief itself. It hands over once the other is ready.
- **Chief can't read its Messages** (say `/bin/bash` lost Full Disk Access): it runs in
  its desktop with only iMessage off, says why in `chief status` and the sidebar, and
  tries again every 30 seconds.

An MCP server that opens windows says so with `needs_desktop: true` in `config.yaml`; it
is not started while the desktop is closed.

### Restarting a Mac's job by hand: `kickstart -k`, never stop-then-start

`sudo launchctl kickstart -k <domain>/com.chief.daemon` kills and relaunches it
atomically (`<domain>` is `system`, or `gui/<chief's uid>` for the desktop job).

**A bootout-first graceful drain is a documented outage.** It leaves an orphan
half-holding the label, the follow-up bootstrap fails, and the daemon stays down
while the caller sees a clean return. The installer has to boot the old job out
first, since bootstrapping a loaded label errors, so it waits for the drain and
retries.

## Releases, and what `chief update` does

Upstream cuts **releases** from a clone, with
`scripts/release.py major|minor|patch [--notes FILE]`. It refuses a dirty tree, a
detached HEAD or a failed done-check, bumps the version in `pyproject.toml` and
`uv.lock` (a stale lock version makes every `uv run` rewrite the lock), commits, tags
`vX.Y.Z`, pushes branch and tag, and publishes a GitHub Release. Its notes are `FILE`,
or else the subject lines since the previous tag.

The done-check isn't run twice. When HEAD is what origin's branch has, CI's run on that
commit decides: the script waits for one queued or still running, and refuses one that
didn't pass. A commit under two minutes old gets a minute for its run to appear. If CI
never ran on it, or GitHub can't be asked, it runs `scripts/check.sh`.

Core code is **read-only** on a box: what chief shapes about itself lives in the
instance dir, outside the checkout. So an update is a switch to a release tag,
taken only from `update.source` (the official repo by default). That source is read
the way a start reads the config, so a config chief could not start from refuses the
update before anything moves.

1. `git ls-remote --tags <source>`, keeping exact `vX.Y.Z` names and ordering
   them **numerically**, so `v0.10.0` beats `v0.9.0`. Untagged branch commits
   and tags fetched from anywhere else are never targets.
2. Fetch the newest tag alone. If it no longer names the listed commit, refuse.
3. HEAD already contains it → "already up to date", return 0.
4. **Dirty guard** on tracked files only; untracked files never count. An
   uncommitted rewrite of `uv.lock` is discarded first: it is `uv run` churn,
   not an edit.
5. Write the marker (the commit to go back to), before anything moves: an update
   that is killed halfway is reverted by the next boot like any broken release.
6. `git merge --ff-only <commit>`. A checkout carrying local commits cannot
   fast-forward: nothing moves, the marker goes back to what it was, return 1.
7. `uv sync --frozen`. On failure, `git reset --keep` to the previous commit,
   sync again, remove the marker, return 1.
8. Print `updated to vX.Y.Z`. Exit `0` updated or nothing to do, `1` refused or
   failed.

From step 3 on it holds a lock beside the marker. A chief that starts meanwhile waits
for the end, 25 minutes at most, and then loads the new code. An update is refused
while another one runs, and while the release before it is still on trial or being
reverted (the boot guard, below).

The daemon runs only a `uv` the shell cannot change (`docs/SECURITY.md`); with
none, its `update` tool refuses before step 4, and the remedy is to install `uv`
in a root-owned directory or run `chief update` from a terminal.

Every update git (ls-remote, fetch, fast-forward) ignores `~/.gitconfig` and the
system config (`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`). On macOS
this also drops the system `osxkeychain` credential helper, so a private https
`update.source` needs its helper in the checkout's own `.git/config`, e.g.
`git -C <checkout> config credential.helper osxkeychain`. See
[SECURITY.md](SECURITY.md) for why.

Chief does this with the `update` tool (no approval card), which then restarts;
the **`self-update` skill** drives it. With subagents running, the tool stops after step
3 and answers what it waits for: up to `subagents.restart_wait_s`, with no new subagent
started. It then reads the config again, does the steps from the start, restarts at once
and reports to the chat that asked. "Update now" ends the wait; stopping chief drops the
update. The owner's `chief update` waits for nothing and restarts nothing: run
`chief stop && chief start`.

**The boot guard.** The entrypoint reads the marker before it imports the app
and clears it once the app is up. A release that is not up within 180 seconds,
or that is booted a second time without ever having been up, is reverted: reset
to the previous commit, `uv sync --frozen`, re-exec. The restart notice then
says it reverted. If that sync fails (no safe `uv`, say), the notice and log say
so: run `uv sync --frozen` in the code dir from a terminal and restart, or
install `uv` in a root-owned directory beforehand. A revert to a release from
before `data/state/` also leaves `chief-old-layout-ran` beside the marker, so the
next update takes in the unanswered messages that release held. Moving the
checkout back by hand leaves no such note, and those messages are not taken in.

Chief keeps its own state files in `data/state/` (CONFIG.md lists them). A release from
before that reads them in `data/`, so a revert to one moves them back first, and the next
update takes them in again. Before moving the checkout back to such a release by hand,
stop chief, move `imessage_cursor*` and the other files CONFIG.md lists from
`data/state/` to `data/`, and delete `data/state/taken-over`. Leave the database and
`inflight_turns.json` where they are.

The marker names where core is reset to, so it lives in the checkout's git
directory (`git rev-parse --git-path chief-update-pending.json`), behind the
same wall as the code, and never in the instance's `data/`, which chief writes:
a forged marker there could put an old release back with no approval card. One
that is unreadable or malformed, or whose previous commit is not a strict
ancestor of its target, is dropped and the boot goes on. The guard does not
cover:

- a release that breaks `entrypoint.py`, `update_guard.py` or their imports,
  since the guard runs from the new code;
- a failure after the app is up;
- the update onto the first release that has the guard, run by the old code.

### A checkout with its own commits

`chief update` refuses it. Keep the commits on a branch, move whatever is still
wanted into the instance (skills, packages, config), then put the current branch
on the release:

```
cd <code dir>
git branch local-changes
git reset --keep vX.Y.Z    # refuses to overwrite uncommitted changes
uv sync --frozen
chief stop && chief start
```

A `self-edit` or `self-update` skill this box had edited is kept, and may still
describe the old behaviour: delete it from `skills/` before the start to take
core's.

### Installed skills are instance data

`skills/` lives in the instance dir, like `config.yaml`, `secrets/`, and
`data/`, outside the checkout: chief edits its own installed skills, and
tracking them made every release collide with that. Tracked *sources* live in
`core-skills/` (core's own) and `packages/*/skills/` (packages'); boot seeds a
core skill into `skills/` when it is missing, and replaces a copy that is still
byte for byte an older version core shipped (read from the checkout's git
history). An edited copy is never overwritten; delete it to take core's again.
A core skill listed in `_RETIRED` (`src/chief/instance_seed.py`) is removed if unedited, else
kept and the owner told once; any other core skill no longer shipped stays installed.
Classifiers and agents are seeded from `core-classifiers/` and `core-agents/` the
same way, and so are installed bundled packages' `classifiers/`: an edited copy
is kept. The starter Soul (`core-memory/Soul.md`) is different: it is written to
`data/memory/Soul.md` only when nothing is there, and never updated.
`Soul.md` and `data/memory/Instructions.md` are read-only to the shell, and
`/rollback` never restores them. Boot makes an empty one where it is missing and
removes a symlink at either, and gives one that has a second hard link a copy of
its own. A symlink at `data/memory` is removed too: boot makes
a real folder, leaves the linked one as it is and tells the owner which it was, to
copy the notes back from. Deleting one of the two is like emptying it: on Linux the next
shell to start makes it again, empty. A shell already running can write a file
that was deleted or replaced under it, as with `config.yaml`, until it restarts.

`agents/` is read-only to the shell as well, and `/rollback` never restores it: chief
changes an agent only through `suggest_agent` or a file tool, each on your card.
A symlink at `agents/` is removed as at `data/memory`, before seeding, so the shipped
agents are there on that same boot. An agent file with a second hard link gets a copy
of its own.
For a classifier, a check that is new in the release is added to the copy, and
the owner is told once per shipped version, with the difference; they settle it on the
Settings page.

### Autonomy and the schedule

`update.autonomy` — `off` (manual only), `clean-only` (default) and `full`, which
both update unattended. It governs *scheduled* runs; the owner asking chief
directly always works.

`update.schedule` is a cron spec (UTC) the installer offers to set. Boot creates
a matching **prompt** schedule — chief woken as a normal turn, so quiet hours and
safe-boundary restarts come for free. Config is the source of truth: chief can
retune or delete the schedule, but clearing the key is what stops it coming back.
A changed key applies with `reload` too.

### The packages clone

After core, the `update` tool and `chief update` fetch the newest commit of
`packages_repo` into `data/packages/`. `packages_only` (`--packages-only` in the
terminal) does only that. Packages alone never restart chief: the answer lists each
installed package whose files changed and what it needs, and new hooks load at the next
start. An MCP server that starts again before that already runs the new files.

- The address comes from `config.yaml` alone, not from the clone's origin. The clone is
  made if it is missing.
- It only moves forward. A clone with changed tracked files, commits of its own, or a
  setting in its `.git/config` that a plain clone doesn't have is left alone, and the
  answer names the reason. So is one whose newest commit would leave an installed
  package with a manifest.yaml that doesn't load. To start over, move `data/packages`
  away, make an empty folder there while chief is stopped, and update again.
- With no network the old clone stays, and core's update doesn't fail because of it.
- Packages are fetched whatever became of core, but not while another update is running
  or a release has yet to come up. A core release that is reverted later does not take
  the packages back with it.
- A move that is cut off is undone at once, or by the next start before any hook loads.
  If that fails, chief starts without the hooks of cloned packages and logs why; the
  next update or start tries again.

Like core's, this git ignores `~/.gitconfig` and the system config, and the clone may
not name a credential helper: a private `packages_repo` needs `ssh://` or `git@`.

### Database upgrades

`data/state/chief.db` carries its schema's version in sqlite's `PRAGMA user_version`.
Each boot (`init_schema`, `src/chief/persistence/db.py`):

- makes a new database from the models and stamps it with the newest version;
- brings one from before versions (0) up to the frozen baseline
  (`persistence/baseline.sql`), adding missing tables and **nullable** columns, and
  calls it version 1;
- runs, in order, the steps in `persistence/steps.py` it hasn't had, with foreign key
  checks off. The way up to the baseline, every missing step and the new stamp are one
  transaction: all of it happens or none does, and a row left pointing at nothing
  (`PRAGMA foreign_key_check`) counts as a failure;
- leaves a database newer than the release knows as it is, and logs an error.

Foreign keys are on for every other connection. Step 2 adds them for squads, rebuilding
the squad and schedule tables, and deletes the rows of squads and posts that no longer
exist, logging how many per table; messages and mail of deleted chats are only counted.

Step 3 stores every time the way messages already do, as UTC date and time text
(`YYYY-MM-DD HH:MM:SS.ffffff`). It rebuilds the mail, group chat post and wake, finished
chat and direct log tables, whose times were epoch numbers, and logs per column how many
it converted; a time it can't read becomes 1970, so what was read stays read. It also
drops five columns older releases left behind (`sessions.model_override`,
`effort_override`, `mcp_tools` and `mcp_hidden`, and `open_cards.question`), logging how
many rows had a value in each. Messages are not touched.

**Going back by hand.** A release from before step 3, checked out by hand after the
update was accepted, fails reading those five tables and writes numbers into them. Put
the saved copy back with it (below); the copy is gone after a week.

Before the first missing step, the whole database is saved as
`data/state/chief.db.before-upgrade`, readable by chief's account alone. If it can't be
saved (a full disk, say), no step runs and the boot fails; a release on trial is then
reverted. There is one copy at most, and the first boot a week or more after it was made
deletes it, so deleted chats don't stay in it for good.

If a release is reverted and its trial had started steps, the copy is put back as soon
as the checkout has moved back, and again just before the restart, so what was saved to
the database during that trial is gone. iMessage is read only once the rest of the boot
is up, so no text goes with it. A copy
from an upgrade that was accepted is never put back. If putting it back fails, the
revert goes on and the restart notice says so. To do it by hand: stop chief, remove
`chief.db-journal`, and copy `chief.db.before-upgrade` over `chief.db`.

**Adding a step.** Every change to the models needs one, a new table included:

1. Write a function taking a sync `Connection` that makes the change in literal SQL (not
   from the models, which go on changing), and append `(next number, function)` to
   `STEPS` in `persistence/steps.py`. It must not commit: the missing steps are all or
   nothing together. A step that rebuilds a table names its columns, never `SELECT *`,
   as old databases keep dropped columns.
2. Never edit a released step, or `baseline.sql`.
3. `tests/persistence/test_persistence_schema.py` fails until the baseline plus all
   steps equals what the models make.

A database from before versions that lacks a `NOT NULL` column can't be brought to the
baseline. A release on trial, or one with steps to run, stops there; otherwise boot logs
an error and carries on. The log names the column; stop chief and add it by hand, with a
default for the rows already there:

```
sqlite3 ~/.chief/data/state/chief.db \
  "ALTER TABLE <table> ADD COLUMN <column> <type> NOT NULL DEFAULT <value>"
```

## Package CLI — `chief-pkg`

```
chief-pkg list [--installed]
chief-pkg search <query> [--installed]
chief-pkg update
chief-pkg verify <name>
```

`verify` is the install postcondition: registry entry present, each skill at
`skills/<basename>/SKILL.md`, each config key in raw config, each secret file
present, each `python_deps` entry importable from the package's own environment
when it has one, else core's, each declared `mcp_servers` entry
present under `mcp_servers` in `config.yaml`. Exits 1 with a problem list.

Outside the sandbox **every invocation refreshes the clone** first, bounded and
fail-soft: 30s for a first clone, 10s for a fetch, `GIT_TERMINAL_PROMPT=0`. A stale
clone is always the better failure. In the sandboxed shell, which has no network and
can't write there, it fetches nothing, and `chief-pkg update` points to the `update`
tool.

## Letting chief read your own messages

On a Mac, chief can watch your conversations as well as its own: set
`imessage.owner_db_path` to your `chat.db` and `imessage.self_handles` to chief's own
handles **together**. The boot rejects one without the other, because `self_handles`
is all that stops chief from reading its own replies back out of your store. Two
grants are yours to make:

- `~/Library/Messages` is `drwx------`, so share it with chief's group:
  `sudo chgrp -R chief ~/Library/Messages && sudo chmod -R g+rX ~/Library/Messages`,
  from a terminal that has Full Disk Access itself, or macOS refuses it.
- macOS privacy grants are **per account**: chief's needs its own Full Disk Access,
  given from chief's own login (`packages/build-imessage/INSTALL.md` walks it).

Without either, chief logs `dropping unreadable …` and runs on its own store alone.

**macOS 26 `chat.db` has schema drift** — no `account` table, `chat.service` is now
`service_name`. `POLL_QUERY` touches neither, but check anything you write by hand
against the real schema, not the one you remember.
