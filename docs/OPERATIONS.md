# OPERATIONS — install, service, update

How chief gets onto a machine and how it moves forward. Host-native: no
containers, no migrations — the schema is created at boot by the new tree's code.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/Wilcus-Industries/chief/main/bootstrap.sh | bash
```

`bootstrap.sh` accepts `--dir DIR`, `--ref TAG`, `--no-service`, `--no-launch`,
`--non-interactive`, and does:

1. **Detect OS** — Darwin, or Linux with a debian-family `ID`/`ID_LIKE`. Anything
   else Linux gets a best-effort warning; anything else fails.
2. **Prereqs** — Homebrew (macOS), git, uv.
3. **Fetch** — clone to `~/.local/share/chief` (or `--dir`), checkout the newest
   tag or `--ref`. **A dirty tree skips the checkout with a warning** and never
   destroys local state.
4. `exec bash ./install.sh`.

`install.sh` is idempotent and does prereq checks → scaffold the instance dir
(`~/.chief`, or `CHIEF_HOME`, mode 0700, with `data/` and `secrets/`) →
`uv sync` → wizard → **dedicated account** → launcher → service → launch. From a
clone, run it directly to skip the bootstrap. `--single-user` skips the account
offer; `--non-interactive` never offers it at all.

The launcher written to `~/.local/bin/chief` bakes in the repo dir, instance dir
and uv path, exports `CHIEF_HOME` (one already set wins), `cd`s to the repo, and
dispatches: `run` execs the entrypoint directly, everything else execs
`python -m chief.install <cmd>`. Both then move into the instance dir, so the
relative paths below are under it ([CONFIG.md](./CONFIG.md#on-disk-layout)).

The dispatch part of the launcher (everything from `cd "$REPO_DIR"` down) is not
baked in: it is `src/chief/install/launcher.sh` in the checkout. Each `chief`
command, and each daemon boot that accepts its release, rewrites the installed
body to match and keeps the header, so a new command such as `squad` reaches a
box after `chief update` and a restart, with no `install.sh` rerun. The daemon
refreshes the launcher of the account it runs as; for a dedicated install that is
not yours, so your own `chief` commands do the refresh. A launcher that predates a
command says `unknown command: <name>`: run `chief status` once to refresh it.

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

### The dedicated system account

Default on, both platforms, **interactive only** — a scripted run refuses rather
than adding a system user unattended. Runs *after* the wizard on purpose: the
plan chowns the tree and what the wizard wrote, locks down `secrets/`, and
moves the instance into chief's home.

Three cases, asked once: **create** the account (default, name overridable),
install into an account that **already exists**, or **decline** and get exactly
today's single-user install. Declining anywhere — the first question, or the
confirmation before anything runs — lands on the same supported fallback.

Everything it would run is printed first, then executed step by step, stopping
at the first failure. `sudo` prompts on the **terminal**, not on stdin, which is
what lets this work through `curl … | bash`. Passwords never appear in an argv;
they go in on stdin. The whole plan is pure data in `install/account.py` +
`install/account_steps.py` and is pinned byte-for-byte in `tests/install/test_install.py`.

What the plan covers: the account (non-admin — chief must log in graphically,
and an admin chief would be root-equivalent via its shell tool), a shared group
with both users in it, the tree and the instance dir chowned to chief and
group-writable with setgid inheritance, the instance's `secrets/` carved back
out chief-only, the instance moved to chief's `~/.chief` (chief's home gets
group traversal, and a link is left at the old path), chief's git identity
(git commits fail without one), `safe.directory` in the owner's
git config (git refuses to work on a tree owned by another user), lingering on
Linux, and the file grants the wizard asked about. `install.sh` points the
launcher and the service at the moved instance. Chief has to be able to reach
the tree under your home, so `install.sh` checks and stops if a `0700` parent
is in the way. An account that already has a `~/.chief` of its own is never
overwritten: the plan stops before anything changes hands.

Taking the account also sets `imessage.mode: dedicated` in `config.yaml`.

Run it on its own with `chief account` (or `python -m chief.install account`).

### The login session — why the install ends without starting the daemon

Messages only delivers into a **real graphical session**, and there is no
supported or unsupported-but-working way to manufacture one for a chosen user
from a root context at boot. So the installer detects the machine's
disk-encryption state (`fdesetup status`) and picks:

- **Unencrypted** → the supported automatic-login path
  (`sysadminctl -autologin set`). Chief owns the console; the owner switches to
  their own account; unattended reboots survive. macOS refuses this when the
  account's login password matches its Apple ID password, so the installer
  checks and re-asks.
- **Encrypted, or an unreadable state** → screen sharing is enabled and the
  reconnect is a **documented human step**: after each reboot, unlock the disk
  at the console as yourself, then connect Screen Sharing to `vnc://127.0.0.1`
  and log in as chief. That login is what creates the session. An unreadable
  state takes this branch on purpose — automatic login on an encrypted disk
  silently does nothing.

Because chief has no session yet at install time, a launchd agent cannot be
bootstrapped into one. The installer therefore **writes the service definition
into chief's home and exits without starting anything**, printing the remaining
steps. The agent loads at chief's first login.

### The boot check

Automatic login is documented to break silently after an OS update, so the state
is reported rather than inferred from chief going quiet. `read_posture()`
(`install/posture.py`) probes the encryption setting, the automatic-login
setting and whether a GUI domain exists for the uid, and names the failure
modes. It surfaces in exactly two places, both required and neither a push
channel: `chief status`, and the web sidebar (polling `/posture` every 10s,
red when not `ok`).

## Commands

```
chief status     # service + web UI state
chief update     # switch to the newest release
chief check-updates  # is a newer core release out? (changes nothing)
chief release <part>  # cut a release — upstream repo only, never a box
chief start      # / stop
chief run        # foreground, instead of the service
chief wizard     # re-run the first-run wizard
chief account    # give chief its own system user (interactive only)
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
instance's `data/` and `secrets/`; without `--purge-data` it explicitly says both were kept. It then
asks about the **system account** separately — `--remove-account` /
`--keep-account` are the non-interactive answers, and keeping is the default,
because chief's home holds its own message store and the dedicated Apple ID's
whole conversation lives there.

The question is only asked when the **sealed account record** names the
account this install set chief up with — created *or* adopted
(`mode=existing`) — and that account still resolves to a real passwd entry
with the uid the record holds. The record lives outside the tree, in a
root-owned directory chief cannot write: `/Library/Application Support/chief/account`
on macOS, `/var/lib/chief/account` on Linux. The account step writes it as
root (`install -o root -m 0644`) once the account exists, whether it ran from
`install.sh` or a bare `chief account`; re-runs that skip or decline the offer
leave it alone, and `--purge-data` never touches it. A successful account
removal deletes it as its last root step, then deletes the `~/.chief` link the
install left in your home, which now points nowhere. If you installed with a
custom `CHIEF_HOME`, set it to that path for the uninstall so its link goes too.
A real directory is never deleted, and the link stays if the account does.

Uninstall believes the record only when it is a single-linked regular file
owned by root or by you, writable by nobody else, in a directory chain with no
symlinks that nobody else can write, and with a matching uid. It never removes
root or the account running the uninstall, and any name other than `chief`
must be typed back — `--yes` alone never removes a custom-named account. A
single-user install has no record, so it is never offered the deletion and
`--remove-account` there is a no-op rather than a `userdel` aimed at whatever
pre-existing account happens to be named `chief`. An adopted account is
removable the same way a created one is, so on an `existing` install
`--remove-account` deletes a user that predates chief, home and all.

**Installs from before the sealed record** kept it at `data/account-setup`,
inside the tree chief owns. Nothing there can be trusted to pick an account
for `userdel`, so uninstall leaves the account alone and says why. Remove it by
hand (`sudo sysadminctl -deleteUser chief -secure` and
`sudo dseditgroup -o delete chief` on macOS), or seal a record by re-running
the account step. `chief status` still reads the old file, since it only
displays it.

## Waiting approvals: `/approvals`

`/approvals` lists every approval card still open, on any thread, oldest first,
with its age. It only lists: answer a card in its own thread (`yes N` / `no N`,
or its buttons). The card of a squad member, or of a session with a
proxy, says `(answer in <thread>)`, its leader's or proxy's: answer it there instead. A
member's call still held for its leader is not listed: you are asked only if the leader
escalates it. A restart keeps each still-open card; the next boot tells the session
what became of it (approved, denied, or did not run). See SECURITY.md.

## One chat for many sessions: `/proxy`

`/proxy on` in a web chat makes your primary thread its proxy: its news and approval
cards reach you there, and you answer there. `/proxy <session>` picks another of your
chats, `/proxy off` goes back to direct, and `/proxy` alone shows the setting.
`/squad proxy <squad> [on|off|<session>]` does the same for a squad's leader, from
anywhere, and the web page has it under Chat settings. You can still type in the
session itself. If you delete the proxy, its sessions go back to direct and you are
told.

## Instance history and `/rollback`

The instance dir is its own git repo, created at boot. Every turn that changes
it gets one commit, `<thread>: <first line of the message>`; a boot commits
anything left outstanding as `boot: instance baseline`. Never tracked (listed in
its `.git/info/exclude`, which no turn or rollback restores): `secrets/`, databases,
sockets, logs, `data/audit.jsonl`, the lock, caches, squad worktrees (`worktrees/`) and
the iMessage read cursor. Rollback never restores the cursor, even from an older commit
that tracked it: that would replay messages already handled. Nested git repos are
skipped too. The code checkout is never committed to this way. Only the daemon writes
the instance's `.git`: the shell can read its history but not commit there.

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

## The service

macOS uses a launchd agent (`com.chief.daemon`, plist in `~/Library/LaunchAgents`);
Linux uses a systemd user unit (`chief.service` in `~/.config/systemd/user`).
Either one runs in the instance dir and sets `CHIEF_HOME` to it; the launchd
agent logs to `data/chief.log` there.
Both set an explicit `PATH` so the service can reach `uv`.

On macOS the plist runs the launcher as `/bin/bash <launcher> run`, not via its
`#!/usr/bin/env bash` shebang. Reading Messages' `chat.db` needs **Full Disk
Access**, which macOS attributes to the job's first binary. Grant it once to
`/bin/bash` (System Settings → Privacy & Security → Full Disk Access, ⌘⇧G).
Apple's bash keeps its path and signature across updates; Homebrew's bash (or
`uv`) gets a new Cellar path on every `brew upgrade` and silently loses the
grant at the next restart, leaving every iMessage poll failing with `unable to
open database file`.

launchd uses `KeepAlive={"SuccessfulExit": False}` — restart on crash, but let
`chief stop` actually stop it. Linux additionally attempts `loginctl enable-linger`
best-effort; a failure only warns (it autostarts at login, but not before you log
in after a reboot).

### Restart is `kickstart -k`, never stop-then-start

On macOS, `restart` uses `launchctl kickstart -k` — SIGKILL and relaunch,
atomically. Only if that fails (label not loaded) does it bootstrap then kickstart.

**A bootout-first graceful drain is the documented outage.** It leaves an orphan
half-holding the label, the follow-up bootstrap fails, and the daemon stays down
while the caller sees a clean return. Don't reintroduce it.

`install` also boots out first before writing the plist, because bootstrapping an
already-loaded label errors.

## Releases, and what `chief update` does

Upstream cuts **releases**: `chief release [major|minor|patch]` refuses a dirty
tree, a detached HEAD or a red done-check, bumps the version in
`pyproject.toml` and `uv.lock` (a stale lock version makes every `uv run`
rewrite the lock), commits, tags
`vX.Y.Z`, pushes branch and tag, and publishes a GitHub Release whose notes are
the subject lines since the previous tag. Boxes consume releases; never run this
on one.

Core code is **read-only** on a box: what chief shapes about itself lives in the
instance dir, outside the checkout. So an update is a switch to a release tag,
taken only from `update.source` (the official repo by default).

1. `git ls-remote --tags <source>`, keeping exact `vX.Y.Z` names and ordering
   them **numerically**, so `v0.10.0` beats `v0.9.0`. Untagged branch commits
   and tags fetched from anywhere else are never targets.
2. Fetch the newest tag alone. If it no longer names the listed commit, refuse.
3. HEAD already contains it → "already up to date", return 0.
4. **Dirty guard** on tracked files only; untracked files never count. An
   uncommitted rewrite of `uv.lock` is discarded first: it is `uv run` churn,
   not an edit.
5. `git merge --ff-only <commit>`. A checkout carrying local commits cannot
   fast-forward: nothing moves, return 1.
6. `uv sync --frozen`. On failure, `git reset --keep` to the previous commit,
   sync again, return 1.
7. Write the marker (the commit to go back to) and print `updated to vX.Y.Z`.
   Exit `0` updated or nothing to do, `1` refused or failed.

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
the **`self-update` skill** drives it. The owner's `chief update` restarts
nothing: run `chief stop && chief start`.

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
A core skill listed in `_RETIRED` (`src/chief/home.py`) is removed if unedited, else
kept and the owner told once; any other core skill no longer shipped stays installed.
Classifiers and agents are seeded from `core-classifiers/` and `core-agents/` the
same way, and so are installed bundled packages' `classifiers/`: an edited copy
is kept, and the owner is told once in the primary thread that it is out of date.

### Autonomy and the schedule

`update.autonomy` — `off` (manual only), `clean-only` (default) and `full`, which
both update unattended. It governs *scheduled* runs; the owner asking chief
directly always works.

`update.schedule` is a cron spec (UTC) the installer offers to set. Boot creates
a matching **prompt** schedule — chief woken as a normal turn, so quiet hours and
safe-boundary restarts come for free. Config is the source of truth: chief can
retune or delete the schedule, but clearing the key is what stops it coming back.

Cloned packages update separately via `chief-pkg update`, which restarts nothing.

### There are no migrations — boot adds new nullable columns

`init_schema` (`src/chief/persistence/db.py`) creates missing tables and adds missing
**nullable** columns to `data/state/chief.db`. It never renames, retypes or drops
one, and never adds an index or unique rule to a table that exists. So a released
table may only gain nullable columns. `tests/persistence/test_persistence_schema.py`
checks the models against the newest tag; list a deliberate removal in its `DROPPED`.

If a release needs a column boot can't add, its first boot stops and the next one goes
back to the previous release. On a release already accepted, boot logs an error and
carries on, since there is nothing to go back to. A box in that state also turns down
every later update that needs the column. The log names it; stop chief and add it by
hand, with a default for the rows already there:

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

**Every invocation refreshes the clone** (clone-if-missing, then pull), and both
are bounded and fail-soft — 30s clone, 10s pull, `GIT_TERMINAL_PROMPT=0`. The
reason: `chief-pkg` runs through the single dispatcher, so a hanging git command
hangs the whole daemon. A stale clone is always the better failure.

## Migrating a live box to the dedicated account

A human runs this, once, on one machine. There is no `chief migrate` command and
there should not be — every step below wants eyes on it. Write the abort path
down **before** starting; it is the last section here.

**Before you touch anything**

1. Take a full backup of the instance dir (`data/`, `secrets/`, `config.yaml`,
   `skills/`) and of the tree (the git history — any local commits it carries
   are not recoverable from upstream).
2. Note the current service definition's path and contents, and where the tree
   lives now. That pair is what the abort path restores.
3. `chief status` and record it. This is the "known good" you are comparing to.
4. Create chief's Apple ID (email-only) but do **not** sign in yet.
5. Check the machine's disk-encryption state — it decides the session mechanism
   and therefore whether reboots are unattended.

**The migration**

6. `chief stop`. Delete `packages_dir` and `compaction.prompt_file` from
   `config.yaml` if set: relative paths now resolve against the instance dir.
7. Move the tree to its permanent home if it is not there already, and run
   `chief account` from inside it (or re-run `install.sh`). Answer the two file
   grant questions deliberately; the default is none and none is usually right.
   A grant is refused, naming the path at fault and the next step, when a
   directory above it is someone else's or writable by others (sticky ones
   like `/tmp` included), or when something inside it is: not yours, writable
   by others (`chmod go-w` it), carrying a POSIX ACL (`setfacl -b` it — chmod
   cannot clear one), a socket, pipe or device, unreadable to you, or a file
   with a hard link to a name outside the tree (in either mode; links between
   two names inside the tree are fine). A directory inside it others can write
   is what an earlier write grant to chief leaves, and a re-grant of such a
   tree can never be checked safely — chief could plant a link between the
   check and the `chgrp` — so run `chmod -R go-w <dir>` first and grant again,
   read or write. `chmod` does not undo a link chief planted while it could
   write there; the hard-link rule is what catches one pointing outside. When it
   fires, look before you copy: `find ~ -samefile <path>` shows the other name,
   and if you did not link it there, delete the name inside the grant — a copy
   would hand chief the other file's contents. Symlinks inside are fine: no grant step
   follows a link it meets. A tree of over 100,000 entries is refused rather
   than walked; grant a smaller one. Grants may not overlap: a path equal to,
   inside or above one already granted, in either list, or chief's install
   tree or instance dir, is refused — grant only the outer one, in one mode. Overlap is judged
   on the directories themselves, not their spelling, since macOS's disk is
   case-insensitive. macOS ACLs are not visible to the check
   (`ls -le` shows them), so remove any on a tree before granting it.
8. Confirm the instance's `secrets/` is chief-only, and that the tree and the
   rest of the instance dir are group-editable by you.
9. Set `imessage.owner_handles` to your handle, `imessage.self_handles` to
   chief's new one, and `imessage.owner_db_path` to your own `chat.db` if you
   want your existing monitors to keep working. `imessage.mode` is already
   `dedicated`. Set `self_handles` and `owner_db_path` **together** — the boot
   rejects one without the other, because `self_handles` is the only thing
   stopping chief from reading its own replies back out of your store.
   Reaching your store needs two grants the account plan does not make for you:
   `~/Library/Messages` is `drwx------`, so aim a read grant at it
   (`sudo chgrp -R chief ~/Library/Messages && sudo chmod -R g+rX ~/Library/Messages`,
   from a terminal that has Full Disk Access itself, or macOS refuses it),
   and macOS TCC is **per user** — chief's account needs its own Full Disk
   Access grant, given from chief's own login session in step 10
   (`packages/build-imessage/INSTALL.md` walks the same screen). Without either,
   chief logs `dropping unreadable …` and runs on its own store alone.
10. Log in as chief (console, or Screen Sharing to `vnc://127.0.0.1` on an
    encrypted disk) and sign Messages into chief's Apple ID. One iMessage
    account per user session — this is the step the whole design rests on.
11. Make sure `uv` is on chief's PATH, then let the service load, or start it by
    hand from chief's session.

**The gate — the feature is not done until all six pass, by hand**

12. The web UI is reachable at `http://127.0.0.1:8130/` from your own session
    (loopback is machine-wide).
13. A text from your phone to chief's **new** address arrives.
14. Chief's reply comes back, and does **not** poll back in as input.
15. A `restart` asked in chat comes back with "restart success".
16. A scheduled task fires.
17. All of the above still true after one full reboot — including whatever the
    session mechanism requires of you.

**Aborting, at any step**

1. Stop the new service (`launchctl bootout` + `pkill -9 -f chief.entrypoint` on
   macOS; plain `kickstart -k` orphans the python child).
2. Restore the tree to its original location from the backup.
3. Reinstall the previous service definition, exactly as recorded in step 2.
4. Set `imessage.mode` back to `self` and clear `owner_db_path` /
   `self_handles`.
5. Start it and confirm the old posture works — a text to yourself gets a
   prefixed reply, and `chief status` matches what you recorded in step 3.

Signing chief's Apple ID out again is optional; the old self-chat thread is
inert either way. Conversation history does not migrate — the dedicated
conversation starts fresh, by design.

### Two traps this box has already hit

- **Don't `checkout` over local commits.** A box from before core became
  read-only may still carry them; see "A checkout with its own commits" above.
- **macOS 26 `chat.db` has schema drift** — no `account` table, `chat.service`
  is now `service_name`. `POLL_QUERY` touches neither, but anything you write by
  hand against that store during migration should be checked against the real
  schema, not the one you remember.
