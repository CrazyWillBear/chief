"""The instance is a git repo: one commit per turn that changed it, restorable.

Only the instance, never the code checkout — see :class:`InstanceHistory`.
"""

import asyncio
import logging
import subprocess
from pathlib import Path

from chief.gitrun import run_git
from chief.home import code_dir

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 30.0
#: Private, noisy or rebuildable instance files that history never holds.
IGNORED = (
    "secrets/",
    "*.db",
    "*.db-*",
    "*.sqlite*",
    "*.sock",
    "*.log",
    "data/chief.lock",
    "data/audit.jsonl",
    "__pycache__/",
    ".venv/",
    ".cache/",
    "*_cache/",
    "node_modules/",
)
# No dependence on the box's global git identity or signing setup.
_AS_CHIEF = (
    "-c",
    "user.name=chief",
    "-c",
    "user.email=chief@localhost",
    "-c",
    "commit.gpgsign=false",
)
_SUMMARY_CHARS = 72


class InstanceHistory:
    """The git history of the instance directory. No method ever raises."""

    def __init__(self, root: Path) -> None:
        """Bind to an instance directory.

        Args:
            root: The instance. If it is the code checkout or inside it, every
                method does nothing: the daemon must never commit into code.
        """
        self._root = root
        self._lock = asyncio.Lock()
        self._enabled = not root.resolve().is_relative_to(code_dir())

    async def ensure(self) -> None:
        """Create the repo and ignore list, and commit anything outstanding."""
        if not self._enabled:
            return
        async with self._lock:
            await asyncio.to_thread(self._ensure)

    async def commit_turn(self, thread_key: str, text: str) -> str | None:
        """Commit every instance change under the turn that made it.

        Args:
            thread_key: The turn's thread.
            text: The turn's user text; its first line names the commit.

        Returns:
            The short sha, or None when nothing changed (or git failed).
        """
        if not self._enabled:
            return None
        first = next((line for line in text.splitlines() if line.strip()), "")
        summary = " ".join(first.split())[:_SUMMARY_CHARS]
        async with self._lock:
            return await asyncio.to_thread(self._commit_all, f"{thread_key}: {summary}")

    async def recent(self, limit: int = 10) -> list[str]:
        """List the latest commits, newest first.

        Args:
            limit: How many to list.

        Returns:
            ``"<sha> <subject>"`` lines.
        """
        if not self._enabled:
            return []
        async with self._lock:
            log = await asyncio.to_thread(
                self._git, "log", f"-{limit}", "--format=%h %s"
            )
        return log.stdout.splitlines() if log and log.returncode == 0 else []

    async def rollback(self, commit: str, path: str | None = None) -> str:
        """Restore one file, or the instance, to before a commit.

        Args:
            commit: The turn's commit.
            path: Instance-relative file; everything tracked when omitted.

        Returns:
            What was restored, or an ``error: …`` string.
        """
        if not self._enabled:
            return "error: instance history is disabled"
        if path and (Path(path).is_absolute() or ".." in Path(path).parts):
            return "error: path must be relative to the instance"
        async with self._lock:
            return await asyncio.to_thread(self._rollback, commit, path)

    def _rollback(self, commit: str, path: str | None) -> str:
        found = self._git(
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{commit}^{{commit}}",
        )
        if found is None or found.returncode != 0:
            return f"error: unknown commit {commit!r}"
        # --staged with --worktree also deletes what did not exist at the source.
        restored = self._git(
            "restore",
            f"--source={found.stdout.strip()}^",
            "--staged",
            "--worktree",
            "--",
            path or ".",
        )
        if restored is None or restored.returncode != 0:
            reason = restored.stderr.strip() if restored else "git failed"
            return f"error: could not restore: {reason}"
        if not self._staged():
            return "nothing to restore"
        what = path or "instance"
        if self._commit(f"rollback: {what} to before {commit}") is None:
            return "error: restored the files but could not commit them"
        return f"restored {path or 'the instance'} to before {commit}"

    def _ensure(self) -> None:
        try:
            if not (self._root / ".git").exists():
                self._git("init", "--quiet")
            ignore = self._root / ".gitignore"
            text = ignore.read_text() if ignore.exists() else ""
            missing = [line for line in IGNORED if line not in text.splitlines()]
            if missing:
                gap = "\n" if text and not text.endswith("\n") else ""
                ignore.write_text(text + gap + "\n".join(missing) + "\n")
        except OSError:
            # Without the ignore list a commit could take secrets.
            logger.exception("could not set up instance history in %s", self._root)
            self._enabled = False
            return
        self._commit_all("boot: instance baseline")

    def _commit_all(self, message: str) -> str | None:
        # One unaddable entry (a nested repo with no commit) must not stop the rest.
        self._git("add", "-A", "--ignore-errors")
        return self._commit(message) if self._staged() else None

    def _staged(self) -> bool:
        diff = self._git("diff", "--cached", "--quiet", quiet=(1,))
        return diff is not None and diff.returncode == 1

    def _commit(self, message: str) -> str | None:
        done = self._git(*_AS_CHIEF, "commit", "--quiet", "-m", message)
        if done is None or done.returncode != 0:
            return None
        sha = self._git("rev-parse", "--short", "HEAD")
        return sha.stdout.strip() if sha else None

    def _git(
        self, *args: str, quiet: tuple[int, ...] = ()
    ) -> "subprocess.CompletedProcess[str] | None":
        """Run git in the instance, logging any failure.

        Args:
            *args: Arguments to ``git``.
            quiet: Non-zero exit codes that are answers, not failures.

        Returns:
            The completed process, or None when git could not run.
        """
        try:
            done = run_git(self._root, *args, timeout=GIT_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            logger.exception("git %s failed in %s", args, self._root)
            return None
        if done.returncode not in (0, *quiet):
            logger.warning("git %s: %s", args, done.stderr.strip())
        return done
