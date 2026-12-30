# Contributing

chief is a personal project in active alpha — things move around weekly.
Issues are very welcome: bugs, sharp edges in the install, design questions.
PRs are accepted, but open an issue first for anything non-trivial so you
don't build against code that's about to change.

## Dev setup

```sh
git clone https://github.com/Wilcus-Industries/chief
cd chief
uv sync --group dev
CHIEF_DEV=1 CHIEF_HOME=/tmp/chief-dev uv run python -m chief.entrypoint
```

Installed, chief only runs as its own account. `CHIEF_DEV=1` lets it run as you, from
a clone: it can then do anything you can, so never use that for real.

## The done-check

Every change must pass all four before it's done:

```sh
uv run pytest
uv run ruff format --check .
uv run ruff check .
uv run mypy .
```

`scripts/check.sh` runs all four at once. CI runs it too, plus `shellcheck` on the
installer scripts.

## Conventions

- [STYLEGUIDE.md](./STYLEGUIDE.md) is the rulebook — read it first.
- Write tests first. One job per file; past 600 lines CI asks for a reason.
- Packages generally belong in
  [chief-packages](https://github.com/Wilcus-Industries/chief-packages), not
  this repo — see [CLAUDE.md](./CLAUDE.md) for the boundary.

## Security

Don't open public issues for vulnerabilities — see the
[security policy](./.github/SECURITY.md).
