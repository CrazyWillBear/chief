Source copies of core's subagents, seeded into the instance's `agents/` when
missing. An unedited older copy is replaced; an edited one is never overwritten.

One <name>.md per agent (frontmatter: name, description, optional `tools` (a YAML
list; omitted = every tool a subagent may use), optional `model`; body: its system
prompt). Core's `PREAMBLE` is prepended to every prompt, so leave it out. The
owner's global `<instructions>` (`data/memory/Instructions.md`) follows it, then
the body. A subagent never gets Soul or a session's own instructions, so do not
copy either into a body.

`general` is the default: `spawn_agent` with no `name` runs it. Deleting
`agents/general.md` makes a no-name spawn fail until the next boot re-seeds core's
copy.
