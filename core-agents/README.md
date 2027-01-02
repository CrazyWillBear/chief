Source copies of core's subagents, seeded into the instance's `agents/` when
missing. An unedited older copy is replaced; an edited one is never overwritten.

One <name>.md per agent (frontmatter: name, description, `permission_groups` (a YAML
list of groups the run may use, added up; the older `tool_profile: x` means `[x]`
and can't stand beside `tools`),
optional `tools` and `deny_tools` globs, optional `model` (a model or a model
profile); body: its system prompt).
A file with neither groups nor `tools` means "Same as the chat": its runs get the
permissions of the chat that started them, as they are at each call (a spawn may
still narrow them). `general` ships this way. One with `tools` alone gets those.
A file that asks for more than its chat has starts only after the owner's yes on a
card, each time, and so does each later message from that chat to the run. Core's
`PREAMBLE`
is prepended to every prompt, so leave it out. The owner's global `<instructions>`
(`data/memory/Instructions.md`) follows it, then the body. A subagent never gets
Soul or a session's own instructions, so do not copy either into a body.

`general` is the default: `spawn_agent` with no `name` runs it. Deleting
`agents/general.md` makes a no-name spawn fail until the next boot re-seeds core's
copy.
