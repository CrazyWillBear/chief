Core's own skills, tracked — the **source** copies. One directory per skill
with a SKILL.md (frontmatter: name, description; body: instructions).

The **installed** copies live in `skills/` in the instance dir (`~/.chief`,
beside `config.yaml`, `secrets/`, and `data/`): chief edits its own installed
skills, and tracking them made every release collide with that. Boot seeds a
core skill from here when it is missing, and replaces a copy that is still an
unedited older version; an edited copy is never overwritten. A core skill listed in
`_RETIRED` (`src/chief/instance_seed.py`) is removed from `skills/` if unedited, else kept and
the owner told once. Any other skill dropped from here stays installed.
Packages copy their own skills into `skills/` the same way, and the agent can author
its own there with its file tools.
