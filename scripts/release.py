#!/usr/bin/env -S uv run python
"""Cut a release boxes can update onto: scripts/release.py major|minor|patch.

A release is a ``vX.Y.Z`` tag plus a GitHub Release. Every box fast-forwards onto it,
so it is only cut from a clean tree whose done-check passed. CI's result on this very
commit counts, once CI has ended; if CI never ran on it, scripts/check.sh runs here.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from chief.gitrun import run_git
from chief.install import releases

ROOT = Path(__file__).resolve().parent.parent

WORKFLOW = "ci.yml"
#: The job in it that passes only when every other one did.
CHECK_RUN = "pytest + ruff + mypy"
POLL_SECONDS = 15
#: GitHub takes a moment to create the CI run of a new commit: one younger than the
#: first gets the second for its run to appear.
NEW_COMMIT_SECONDS = 120
RUN_APPEARS_SECONDS = 60

_VERSION_LINES = {
    "pyproject.toml": re.compile(r'^(version\s*=\s*")[^"]*"', re.MULTILINE),
    # A stale lock version makes every `uv run` rewrite uv.lock (#157).
    "uv.lock": re.compile(r'^(name = "chief"\nversion = ")[^"]*"', re.MULTILINE),
}


def main(argv: Sequence[str] | None = None) -> int:
    """Cut a release from the checkout this script is in.

    Args:
        argv: The arguments after the program name; None reads ``sys.argv``.

    Returns:
        The process exit code: ``0`` released, ``1`` refused or failed.
    """
    parser = argparse.ArgumentParser(description="Cut a release of chief.")
    parser.add_argument("part", choices=("major", "minor", "patch"))
    parser.add_argument(
        "--notes",
        type=Path,
        metavar="FILE",
        help="the release notes (default: the commit subjects since the last release)",
    )
    args = parser.parse_args(argv)
    if args.notes and not args.notes.is_file():
        parser.error(f"no such notes file: {args.notes}")
    try:
        _release(args.part, args.notes)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _release(part: str, notes_file: Path | None) -> None:
    if dirty := _git("status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError(f"a release needs a clean tree; uncommitted:\n{dirty}")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise RuntimeError("check out the branch to release from; HEAD is detached")
    version = _next_version(part)
    tag = str(version)
    if _git("tag", "--list", tag):
        raise RuntimeError(f"{tag} already exists")
    _require_passing_check(branch)
    notes = (
        ("--notes-file", str(notes_file.resolve()))
        if notes_file
        else ("--notes", _commit_subjects())
    )
    for name, line in _VERSION_LINES.items():
        _set_version(ROOT / name, line, version)
    _git("add", *_VERSION_LINES)
    _git("commit", "-q", "-m", f"chore(release): {tag}")
    _git("tag", "-a", tag, "-m", tag)
    _git("push", "-q", "origin", branch)
    _git("push", "-q", "origin", tag)
    # Without --verify-tag, gh makes a tag of its own when the push went wrong.
    create = ("release", "create", tag, "--verify-tag", "--title", tag, *notes)
    try:
        _gh(*create)
    except RuntimeError as exc:
        # Boxes update onto the tag, so a missing GitHub Release undoes nothing.
        print(
            f"warning: tag pushed but the GitHub Release failed: {exc}\n"
            f"create it by hand: cd {shlex.quote(str(ROOT))} && "
            f"{shlex.join(('gh', *create))}",
            file=sys.stderr,
        )
    print(f"released {tag} on {branch}.")


def _require_passing_check(branch: str) -> None:
    """Raise unless HEAD's done-check passed, on GitHub or else here."""
    head = _git("rev-parse", "HEAD")
    ref = f"refs/heads/{branch}"
    pushed = _git("ls-remote", "origin", ref) == f"{head}\t{ref}"
    conclusions = _ci_conclusions(head) if pushed else set()
    if conclusions == {"success"}:
        print(f"GitHub's check run on {head[:12]} passed.")
    elif conclusions:
        raise RuntimeError(
            f"GitHub's check run on {head[:12]} did not pass: "
            f"{', '.join(sorted(conclusions))}"
        )
    else:
        print("no CI run on GitHub to go by; running scripts/check.sh", flush=True)
        if subprocess.run([ROOT / "scripts" / "check.sh"], cwd=ROOT).returncode != 0:
            raise RuntimeError("scripts/check.sh failed; nothing released")


def _ci_conclusions(commit: str) -> set[str]:
    """Wait for CI on the commit to end; empty if it never ran, or GitHub won't say."""
    give_up = started = time.time()
    if started - int(_git("show", "-s", "--format=%ct", commit)) < NEW_COMMIT_SECONDS:
        give_up += RUN_APPEARS_SECONDS
    # Unbounded once there is a run: GitHub ends a stuck job itself, and nothing has
    # changed here yet.
    while True:
        try:
            # Runs first: the gate of one that has ended is then in the second answer.
            runs = _ask(f"actions/workflows/{WORKFLOW}/runs", f"head_sha={commit}")
            gates = _ask(f"commits/{commit}/check-runs", f"check_name={CHECK_RUN}")
        except RuntimeError as exc:
            print(f"could not ask GitHub: {exc}", file=sys.stderr)
            return set()
        ended = {run["conclusion"] for run in runs["workflow_runs"]}
        conclusions = {run["conclusion"] for run in gates["check_runs"]}
        found = ended | conclusions
        if None not in found and (found or time.time() >= give_up):
            # Only the gate can pass a commit, so a run that ended without one fails.
            if ended and not conclusions:
                return ended | {f"no {CHECK_RUN}"}
            return conclusions
        print("waiting for CI on GitHub…", flush=True)
        time.sleep(POLL_SECONDS)


def _ask(path: str, field: str) -> Any:
    """Query GitHub's API about this repository."""
    url = f"repos/{{owner}}/{{repo}}/{path}"
    return json.loads(_gh("api", "--method", "GET", url, "-f", field))


def _next_version(part: str) -> releases.Version:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    declared = pyproject["project"]["version"]
    current = releases.parse_version(f"v{declared}")
    if current is None:
        raise RuntimeError(f"pyproject.toml's version is not X.Y.Z: {declared}")
    if part == "major":
        return releases.Version(current.major + 1, 0, 0)
    if part == "minor":
        return releases.Version(current.major, current.minor + 1, 0)
    return releases.Version(current.major, current.minor, current.patch + 1)


def _set_version(path: Path, line: re.Pattern[str], version: releases.Version) -> None:
    text, count = line.subn(rf'\g<1>{version.number}"', path.read_text(), count=1)
    if count != 1:
        raise RuntimeError(f"no version of chief to change in {path}")
    path.write_text(text)


def _commit_subjects() -> str:
    """List the commit subjects since the previous release."""
    earlier = releases.all_releases(ROOT)
    span = f"{earlier[-1].tag}..HEAD" if earlier else "HEAD"
    log = _git("log", "--no-merges", "--format=- %s", span)
    return log or "No changes recorded."


def _git(*args: str) -> str:
    try:
        result = run_git(ROOT, *args, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {args[0]} timed out") from exc
    return _output(result)


def _gh(*args: str) -> str:
    """Run gh in the checkout, which is how it knows the repository."""
    try:
        result = subprocess.run(
            ["gh", *args], cwd=ROOT, capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as exc:  # not installed, or stuck
        raise RuntimeError(f"gh {args[0]}: {exc}") from exc
    return _output(result)


def _output(result: "subprocess.CompletedProcess[str]") -> str:
    if result.returncode != 0:
        said = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{shlex.join(result.args)} failed: {said}")
    return result.stdout.strip()


if __name__ == "__main__":
    sys.exit(main())
