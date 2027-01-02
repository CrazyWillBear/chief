# Chief

A minimal, self-hosted agent daemon you shape into whatever you need.

Chief is a small core plus packages. The same daemon can be a general assistant
on a Mac mini that you text, or a squad of sessions on a Linux box working
through one specific job. What it becomes is up to the packages you install, the
config you set, and the edits you (or it) make.

It's single-owner: your machine, your keys, your data. There's no hosted version
and no multi-user mode.

Status: alpha. Things still move around until v1. The design is written up in
[DESIGN.md](./DESIGN.md).

## The core

The core stays small on purpose:

- **Agent loop** over a provider seam (OpenRouter ships by default).
- **Sessions**: one per thread, each with its own serial queue; threads run
  concurrently. Sessions can create other sessions, spawn subagents, and message
  each other (`session`, `spawn_agent`, `send_msg`).
- **Squads**: a team of sessions led by one. Drag chats together on the web page,
  use `/squad`, or ask Chief. The leader is the point of contact; members share a
  group chat and an optional task board, can each have a git worktree, and
  their approval cards show in the leader's chat.
- **Event bus, monitors, and schedules**: a monitor on a channel (a regex, a
  yes/no judgment, or a classifier) wakes the agent on matching events; cron and
  interval schedules cover recurring work.
- **Tool gate**: code, not prompt. Never/approve lists, a few calls core allows
  outright (the sandboxed shell among them), an approval card for anything in
  between, and always one for changes to safety files. Fails closed.
- **Budget**: an optional monthly spend cap with a warning threshold; at the
  cap it refuses turns, or drops to a `downgrade` model if you configure one.
- **Audit log**: append-only, every tool call and approval.
- **Web UI** at `http://127.0.0.1:8130` for chat, approvals, and monitors.
  Password protected.
- **Self-configuring**: Chief shapes its own config, prompts, skills,
  subagents (which it only suggests; you approve each on a card, or edit them in
  Settings), classifiers, packages, and MCP servers; `reload` applies MCP servers,
  the gate's lists and simple settings such as the budget, and `restart` loads the
  rest that can't go live on their own. Core code is read-only to it.

iMessage is built into the core too. It only works on macOS, and stays off
until the bundled `build-imessage` package sets it up.

Chief has a Soul, its personality, from its first start
(`~/.chief/data/memory/Soul.md`). In the first chat it asks how you'd like it to
be. It only suggests changes, on a card showing the old and new text, and nothing
is written before your yes. For Soul alone you can answer "Always": later Soul
suggestions from chats with nobody but you are then written without a card. You
edit it, and the instructions every chat follows, in the web UI under Settings,
Personality & instructions.

Everything else (Google, a browser, memory, other channels) is a package. A
package can be as simple as a setup script, or walk an OAuth flow and configure
an integration. Ask for one in chat and Chief installs it. More live in
[chief-packages](https://github.com/CrazyWillBear/chief-packages).

## What you can build

**A personal assistant.** Chief on a Mac mini with iMessage: you text it
like any other contact, on its own Apple ID. It watches the conversations you
point it at, keeps a memory, and handles errands on a schedule. The web UI is there for approvals and longer
work.

**A software squad.** Chief headless on a Linux box with one job. A lead session
runs a squad: it adds members (lasting sessions, or temporary ones that finish
their piece), messages them to start, and hears when each stops. Monitors and
schedules keep it running without you. The tool gate bounds what it can run.
Auto mode covers squads when `auto-tool-approval` is installed; otherwise expect
approval cards, and approve the tools it needs up front, since a call whose card
nobody answers never runs. Cap a squad's spend with `/squad limit`. A budget cap
bounds spend if you set one and configure no `downgrade` model (with one, it
switches models and keeps going).

## Install

macOS or Debian-family Linux:

```sh
curl -fsSL https://raw.githubusercontent.com/CrazyWillBear/chief/main/bootstrap.sh | bash
```

Read the script before you run it. The URL above is the whole thing.

You need an OpenRouter API key to chat
(<https://openrouter.ai/settings/keys>). The first-run wizard asks for it, plus
a web password, a monthly spend cap, and an optional TypeSafe key, which lets
the model `jev` screen for prompt injection and answer the other classifiers.

The one-liner installs prerequisites (Homebrew on macOS, apt on Linux), puts Chief's
code in `/opt/chief` at the latest tagged release, and gives Chief its **own account**
on your computer. Chief never runs as you, so it can only reach the files you let it.
You need to be able to use `sudo`; the installer shows every step before running it.
It then runs the wizard, sets Chief up in its own home (`~chief/.chief`: config,
secrets, data, skills), installs the `chief` command and an autostart service, starts
Chief, and opens the web UI. Running it again updates an existing install instead of
wiping it.

It asks whether Chief will use a web browser (and installs Chrome if so) and, on a
Mac, iMessage, which needs an Apple ID of Chief's own. On a Mac either one needs
Chief logged in to its desktop, so the installer opens a Screen Sharing window and
walks you through that first login. After a restart Chief starts by itself, but those
two wait until you log in to the Mac as yourself: a window to Chief's desktop opens, and
you log Chief in with two clicks. For a Mac nobody logs in to, macOS can log Chief in by
itself instead.
The installer says what that makes less safe before it changes anything. Details are
in [docs/OPERATIONS.md](./docs/OPERATIONS.md).

On Linux the prerequisites include `bubblewrap` (`bwrap`), which sandboxes
chief's shell: no network unless you (or auto mode) approve it, no reading
`~/.chief/secrets/`, `~/.ssh` or other common login folders, and no changing chief's code, packages or safety
files (macOS has `sandbox-exec` built in). On a non-Debian distro install git, uv
and bubblewrap yourself first
(Arch: `pacman -S git uv bubblewrap`). Without it chief still runs, its shell
unsandboxed, and tells you so.

From a clone, `./install.sh` does the same without the prerequisite step.

## Running it

```
chief status     # service + web UI state
chief update     # switch to the newest release
chief stop       # stop the daemon (chief start brings it back)
chief run        # run in the foreground instead of the service
chief squad      # squads, as /squad in chat (try: chief squad list --json)
chief session    # web sessions, as /session in chat (new, list, delete, guard, unguard)
chief cli        # chat with Chief in the terminal
chief wizard     # re-run the first-run wizard
chief uninstall  # remove service + launcher; --purge-data removes data too
```

The first conversation is the setup: Chief introduces itself, offers packages
and asks how you'd like it to be. `chief cli` chats with it in the terminal instead. `chief squad`
and `chief session` send their words to the running daemon, quoted as you would
in chat (`chief session new "two words" --message "hi"`).

From your own account `chief` asks for your password, since it runs as Chief.

The code checkout holds only code. Everything that is yours is in `~chief/.chief`;
back that up
(layout in [docs/CONFIG.md](./docs/CONFIG.md#on-disk-layout)).

## How a message flows

Every inbound message (web, iMessage, socket) becomes a `Message(channel,
sender, thread_key, text)` on the event bus and hits one turn loop. The reply
goes back out the channel it came in on, except on your own iMessage thread,
where the agent's words reach your phone only through `text_owner`.

The agent loop is Chief's own, not a vendor SDK. The default tool set is small
(`read_file`, `write_file`, `edit_file`, `shell`, `restart`,
`session`,
`switch_model`, `text_owner`, `monitor`, `schedule`, `load_skill`,
`spawn_agent`, `send_msg`); packages
register anything else, and package install itself is document-driven through
`shell` rather than a dedicated tool.

The done-check: `uv run pytest && uv run ruff format --check . && uv run ruff check . && uv run mypy .`.

More detail is in [DESIGN.md](./DESIGN.md) and [docs/](./docs) (ARCHITECTURE,
LIFECYCLE, SUBSYSTEMS, SECURITY, CONFIG, OPERATIONS, EXTENDING, TESTING).
Contributions follow [CONTRIBUTING.md](./CONTRIBUTING.md) and
[STYLEGUIDE.md](./STYLEGUIDE.md), with the same done-check.
Releases are git tags.

## Security and privacy

Chief holds your keys and reads whatever you connect it to.

- By default it runs as **its own system user**, not as you: its shell tool,
  and file access carry its authority, not yours. You can still read
  and edit its code (shared group); you cannot read its credentials without
  escalating, and it gets no escalation at all. At install time you choose which
  of your directories it may read and write — the default is none. If you
  decline the account it runs as you, exactly as before.
- One documented exception to that boundary: it keeps **read** access to your
  message store, so monitors on your own conversations keep working.
- Single-owner. Unknown senders are logged (metadata only) and never wake the
  agent or get a reply.
- Secrets live in `~/.chief/secrets/` (one per file, `chmod 0600`) or env vars,
  never in tracked files.
- How Chief behaves is prompt and policy; what it's allowed to run is the tool
  gate, which is code. Approval cards appear on the surface you're chatting from.
- The bundled screening package runs a cheap-model check for prompt injection on
  untrusted content, and every public-facing package depends on it. It's a
  baseline; adjust it to your own threat model.
- The TypeSafe key is optional, and setting it sends data to an outside service
  (`api.typesafe.ai`): the output of screened tools (shell, subagents, MCP),
  the messages your monitors watch, any other text chief classifies, and, in
  auto mode, the recent conversation with each call being judged. Without the key,
  or with another model than `jev` as `models.classifier`, the same checks run on
  your own model provider.
- Run Chief on a capable model. It's autonomous and edits itself, so a weak
  model will make messes. Be careful with standing `always` approvals. If you
  want the approval flow to work differently, ask Chief to change it.

## License

MIT, see [LICENSE](./LICENSE).
