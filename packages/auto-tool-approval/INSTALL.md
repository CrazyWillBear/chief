# Installing auto-tool-approval

`<pkg>` = this package's path as `chief-pkg list` prints it.

Adds an owner-toggled **auto mode**: while it is on, a classifier decides each
tool call that would otherwise raise an approval card, answering ALLOW or DENY
instead of asking. It is narrow and default-allow: it denies only a call driven
by text from someone other than the owner, or an obviously harmful one the
owner didn't ask for. It never sees a call the gate settles itself: `never`, the
safety floor and `gate.always_ask` (always a card), what core allows outright,
approved and `read_only` tools. Off by default.

1. Run `bash <pkg>/install.sh` with the `shell` tool. It
   copies `classifiers/tool-approval.md` (never over an existing one) and
   records the install. An existing copy is never overwritten: to move a box
   onto a newer prompt, the owner replaces `classifiers/tool-approval.md` by
   hand (`classifiers/` is a floor path).
2. Optional: set a `models.approval` entry in `config.yaml` for the fallback
   model the judge uses when TypeSafe is unavailable. Without it the judge
   uses `models.default_classifier`.
3. `restart`.
4. Tell the owner the commands:
   - `/auto-mode [on|off] [override]` — the global default. `override` also
     clears every per-session setting.
   - `/auto-mode-this-session [on|off|clear]` — this thread only; beats global.

The owner overrules a denial by saying so in chat ("i approve"): the judge
reads the owner's recent messages and treats an owner approval as final.
