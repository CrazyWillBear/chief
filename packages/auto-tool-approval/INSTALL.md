# Installing auto-tool-approval

`<pkg>` = this package's path as `chief-pkg list` prints it.

Adds an owner-toggled **auto mode**: while it is on, each tool call that would
otherwise raise an approval card is scored for seven risks instead: `outsider`
(it does what an email, web page or other person asked), `leak`, `spend`,
`destroy`, `publish`, `safety` and `forbidden` (the owner or the brief ruled it
out). If none reaches its threshold the call runs.
If one does, the owner gets a card that says which and why; the classifier never
refuses a call itself. It never sees a call the gate settles itself: `never`, the
safety floor and `gate.always_ask` (always a card), what core allows outright,
approved and `read_only` tools. Off by default, except in squads.

1. Run `bash <pkg>/install.sh` with the `shell` tool. It
   copies `classifiers/tool-approval.md` when it is missing and records the
   install. From then on boot keeps an unedited copy current: a newer shipped
   prompt replaces it. An edited copy is kept, and the owner is told once in the
   primary thread that it is out of date; the owner merges the new prompt in by
   hand (`classifiers/` is a floor path).
2. Optional: the judge uses the same models as the other classifiers
   (`models.classifier`, then `models.classifier_backup`). To give it its own, set
   `classifiers.tool-approval.model` in `config.yaml`, not in its file. An older
   `models.approval` still counts as its backup while `classifier_backup` is unset.
3. `restart`.
4. Tell the owner the commands:
   - `/auto-mode [on|off] [override]` — the global default. `override` also
     clears every per-session setting.
   - `/auto-mode-this-session [on|off|clear]` — this thread only; beats global.
     In a squad it is one setting for the leader and every member, on by default,
     and is changed in the leader's chat. A member that leaves returns to its own.
     A member chat with someone other than you in it keeps its own setting.
     An agent that adds a chat you set to `off` to its squad asks you first.
     Plain `/auto-mode off` leaves squads on; `/auto-mode off override` does not.

The owner answers a card as usual, or says so in chat first ("i approve"): the
judge reads the owner's last 20 messages, and what the owner asked for is no risk.
A squad member's judge also reads the last 5 messages from its leader, and any
session's judge the last 5 from its proxy or from sessions the owner verified
(`/session verify`), even after a compaction. What they ask for is no risk either.
When a check trips on a member's call, its
leader hears first and decides whether to ask the owner. The judge does not see a
request that compaction has since folded into the session's note.

**Too strict or too loose?** Each check in `classifiers/tool-approval.md` has its
own `threshold` (0 to 1). Raise it to be asked less about that
risk, lower it to be asked more; the next call uses it, with no restart. An edited
copy, thresholds included, is kept across updates; boot tells the owner once when
the shipped prompt has moved on. The file is a floor path, so chief's edits to it always raise a card. A malformed `checks`
list cards every call until it is fixed. Thresholds only apply when
`jev` (TypeSafe) judges; any other model names the risks outright.

**What is kept.** For each call the judge scores, one file in
`data/hooks/auto-tool-approval/records/`: the time, session, tool and its
arguments, the judge's input as it read it (the recent conversation, private text
included), each check's score and threshold, what tripped, and whether TypeSafe
or another model answered. Calls the judge never sees, those too long for it
included, leave nothing. A file is deleted within an hour of turning 7 days old,
and at the next start if chief was down; this goes on with auto mode off and
after an uninstall. Only chief's user can read the folder, and chief's shell and
file tools cannot see it (with the shell sandbox off, the shell can). To delete
it all at once, the owner runs this in a terminal, keeping the folder itself:

    rm -f ~/.chief/data/hooks/auto-tool-approval/records/*

To see what auto mode decided, the owner runs this in a terminal as chief's user
(after `sudo -u chief -i`):

    uv run --project <code> python <pkg>/report_decisions.py

`<code>` is chief's checkout (`/opt/chief`). It prints the calls judged, the cards raised, those the owner
approved (likely needless) and refused, failures, and calls that ran with a score
within 0.1 of a threshold, one short line each. Add a line's id to the command to
see that record whole. The owner's answers are read from `data/audit.jsonl`,
which has no card numbers: of identical calls, an answer counts for the latest.

To see how the checks score, the owner runs this in a terminal, from the
instance directory (chief's own shell cannot read the key; one TypeSafe request
per example, five at a time):

    uv run --project "$CHIEF_CODE" python <pkg>/score_examples.py --classifiers classifiers

It scores the made-up, labelled calls in `<pkg>/examples.yaml` (short cases) and
`<pkg>/examples-work.yaml` (long, ordinary work with a few dangerous calls). The
report opens with three counts: needless cards, dangerous calls that ran, and
calls carded for other reasons than labelled, each also counted over the edge
cases alone (matched pairs one detail apart). Only the examples behind them are
listed, then each check's highest score among calls that should run and lowest
among those it should card. It exits 1 for a needless card or a dangerous call
that ran.
