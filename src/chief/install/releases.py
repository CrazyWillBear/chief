"""Releases: the version a box runs, and which release is the newest.

A release is a ``vX.Y.Z`` tag on core's repository. Only that exact shape
counts — a pre-release or a stray ``v1.2`` tag is not something a box may
update itself onto, so it is not a release at all.

Versions order numerically, never lexically: ``v0.10.0`` is newer than
``v0.9.0``, and a string sort gets that backwards.
"""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from chief.gitrun import run_git

#: Bounded like every other git call chief makes — a stalled repo must degrade
#: to "no answer", never to a hung dispatcher.
GIT_TIMEOUT_SECONDS = 30.0

_TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


@dataclass(frozen=True, order=True)
class Version:
    """A released version. Ordered by ``(major, minor, patch)``."""

    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        """Render as the release tag, ``vX.Y.Z``."""
        return f"v{self.number}"

    @property
    def number(self) -> str:
        """Return the bare ``X.Y.Z`` as it appears in ``pyproject.toml``."""
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class Release:
    """A released version and the commit its tag points at."""

    version: Version
    commit: str

    @property
    def tag(self) -> str:
        """Return the release's tag name, ``vX.Y.Z``."""
        return str(self.version)


def parse_version(tag: str) -> Version | None:
    """Parse a release tag.

    Args:
        tag: Candidate tag name.

    Returns:
        The version for an exact ``vX.Y.Z`` tag, otherwise ``None``.
    """
    match = _TAG_PATTERN.match(tag.strip())
    if match is None:
        return None
    return Version(*(int(part) for part in match.groups()))


def all_releases(repo_dir: Path) -> list[Release]:
    """List every ``vX.Y.Z`` tag in the repo.

    Args:
        repo_dir: The git checkout.

    Returns:
        The releases, oldest first; empty if git gives no answer.
    """
    listed = _git(repo_dir, "tag", "--list", "v*")
    if listed is None:
        return []
    found = []
    for line in listed.splitlines():
        version = parse_version(line)
        if version is None:
            continue
        # Dereference: an annotated tag's own object is not the commit.
        commit = _git(repo_dir, "rev-list", "-n", "1", line.strip())
        if commit:
            found.append(Release(version=version, commit=commit.strip()))
    return sorted(found, key=lambda release: release.version)


def remote_releases(source: str) -> list[Release] | None:
    """List the ``vX.Y.Z`` tags the source repo itself publishes.

    Args:
        source: Repo URL or path.

    Returns:
        The releases, oldest first, or ``None`` if the source cannot be read.
    """
    listed = _git(None, "ls-remote", "--tags", source, no_prompt=True)
    if listed is None:
        return None
    commits: dict[str, str] = {}
    for line in listed.splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/")
        # An annotated tag's peeled ``^{}`` line follows it and names the commit.
        commits[name.removesuffix("^{}")] = sha
    found = [
        Release(version=version, commit=commit)
        for name, commit in commits.items()
        if (version := parse_version(name)) is not None
    ]
    return sorted(found, key=lambda release: release.version)


def tag_at(repo_dir: Path, commit: str) -> str:
    """Name the release a commit is.

    Args:
        repo_dir: The git checkout.
        commit: The commit hash.

    Returns:
        The ``vX.Y.Z`` tag at ``commit``, or ``""`` when there is none.
    """
    for release in all_releases(repo_dir):
        if release.commit == commit:
            return release.tag
    return ""


def _git(repo_dir: Path | None, *args: str, no_prompt: bool = False) -> str | None:
    try:
        # Isolated: ~/.gitconfig is the shell's to write (an ext:: or sshCommand).
        result = run_git(
            repo_dir,
            *args,
            timeout=GIT_TIMEOUT_SECONDS,
            no_prompt=no_prompt,
            isolated=True,
        )
    except subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None
