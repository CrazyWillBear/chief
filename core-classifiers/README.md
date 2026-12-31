Source copies of core's classifiers, seeded into the instance's `classifiers/`
when missing. An unedited older copy is replaced; an edited one keeps its wording and
only gains checks that are new here. Installed bundled packages' `classifiers/`
(`packages/<name>/classifiers/`) are seeded the same way.

One <name>.md per classifier (frontmatter: name, description, labels (a YAML
list), optional `counts_as_yes` (the label that wakes a monitor on it), optional
`model`, optional `scores`; body: its classification prompt).

The files here name no `model:`: it would beat the owner's `models.classifier`. To
pick one for a single classifier, set `classifiers.<name>.model` in `config.yaml`,
which beats the file's and leaves it unedited. `docs/CONFIG.md` has the whole order.

Classifiers are an internal primitive — there is no
agent-facing tool. Core services (e.g. monitors) call one by name to map an
event to exactly one declared label.

Besides `classify` (one label), `Classifier.score` returns a 0-1 number. The model
`jev` (TypeSafe) is asked a Noul question built from the body, so write the body so
it also reads as "how strongly does this hold?". Any other model picks a label,
which maps to a score: the optional `scores` frontmatter mapping
(`scores: {RELEVANT: 0.7}`), else the first declared label is 1.0 and every other
label 0.0.

A definition may declare `checks` instead of `labels`, for `Classifier.check`:
a list of entries with exactly `name`, `question` (yes is the risk), `threshold`
(0-1) and `reason`. All are asked at once, each trips at its own threshold, and
the body is the guide they share. One malformed entry voids them all.
