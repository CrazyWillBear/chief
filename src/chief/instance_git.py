"""The instance is a git repo: one commit per turn that changed it, restorable.

Only the instance, never the code checkout — see :class:`InstanceHistory`.
"""

import asyncio
import logging
import os
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from chief.gitrun import run_git
from chief.home import code_dir
from chief.instance_repo import clear_locks, untrusted, wall_paths

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 30.0
GC_TIMEOUT = 300.0
#: Git's own ``gc.auto`` default, which the isolated git otherwise zeroes.
_GC_AUTO = 6700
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
#: The daemon's own index under .git: never one the shell could have written.
_INDEX = "chief-index"
_NOTICE_TIMEOUT_SECONDS = 10.0


class InstanceHistory:
    """The git history of the instance directory. No method ever raises."""

    def __init__(self, root: Path, walls: Sequence[Path] = ()) -> None:
        """Bind to an instance directory.

        Args:
            root: The instance. If it is the code checkout or inside it, every
                method does nothing: the daemon must never commit into code.
            walls: What the shell may not change; rollback never restores it.
        """
        self._root = root
        self._lock = asyncio.Lock()
        self._enabled = not root.resolve().is_relative_to(code_dir())
        #: Why history turned itself off at boot, for the owner.
        self.problem: str | None = None
        self._walls = wall_paths(root, walls)

    async def ensure(self) -> None:
        """Create the repo and exclude list, and commit anything outstanding."""
        if not self._enabled:
            return
        async with self._lock:
            await asyncio.to_thread(self._ensure)

    async def notify(self, send: Callable[[str], Awaitable[None]]) -> None:
        """Tell the owner why history turned itself off, if it did.

        Args:
            send: Delivers one message to the owner.
        """
        if self.problem is None:
            return
        text = (
            f"⚠ Instance history is off: {self.problem}. Turns aren't committed "
            "and rollback restores nothing until that is fixed and chief restarts."
        )
        try:
            await asyncio.wait_for(send(text), _NOTICE_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("could not tell the owner instance history is off")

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
            return await asyncio.to_thread(self._log, limit)

    def _log(self, limit: int) -> list[str]:
        log = self._git("log", f"-{limit}", "--format=%h %s", quiet=(128,))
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
        if path and any(Path(path.casefold()).is_relative_to(w) for w in self._walls):
            return f"error: {path} is read-only to the agent"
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
        # The restore overwrites the worktree, so save what is outstanding first.
        self._commit_all(f"saved before rolling back {commit}")
        saved = self._git("diff", "--quiet", "--ignore-submodules", "HEAD", quiet=(1,))
        if saved is None or saved.returncode != 0:
            return "error: could not save the current edits; nothing restored"
        # --staged with --worktree also deletes what did not exist at the source.
        restored = self._git(
            "restore",
            f"--source={found.stdout.strip()}^",
            "--staged",
            "--worktree",
            "--",
            path or ".",
            # Defense in depth: a forged commit can't write behind the walls.
            *(f":(exclude,literal,icase){wall}" for wall in self._walls),
        )
        if restored is None or restored.returncode != 0:
            reason = restored.stderr.strip() if restored else "git failed"
            return f"error: could not restore: {reason}"
        self._unstage_unsafe()
        if not self._staged():
            return "nothing to restore"
        what = path or "instance"
        if self._commit(f"rollback: {what} to before {commit}") is None:
            return "error: restored the files but could not commit them"
        return f"restored {path or 'the instance'} to before {commit}"

    def _ensure(self) -> None:
        try:
            # A link may lead where the shell can write.
            if problem := untrusted(self._root / ".git"):
                self._off(problem)
                return
            clear_locks(self._root / ".git")  # only this process writes it
            # The walls pre-create an empty .git, so check HEAD.
            if not (self._root / ".git" / "HEAD").exists():
                self._git("init", "--quiet")
            # Untracked, so no turn or rollback can change it.
            exclude = self._root / ".git" / "info" / "exclude"
            exclude.parent.mkdir(exist_ok=True)
            text = exclude.read_text() if exclude.exists() else ""
            missing = [line for line in IGNORED if line not in text.splitlines()]
            if missing:
                gap = "\n" if text and not text.endswith("\n") else ""
                exclude.write_text(text + gap + "\n".join(missing) + "\n")
        except OSError:
            # Without the ignore list a commit could take secrets.
            logger.exception("could not set up instance history in %s", self._root)
            self._off("could not write .git/info/exclude")
            return
        # The shell can't write the config, so anything past core.* predates the
        # walls or was planted; a filter or diff driver there would run here.
        keys = self._git("config", "--file", ".git/config", "--name-only", "--list")
        if keys is None or keys.returncode != 0:
            self._off("could not read .git/config")
            return
        if odd := [key for key in keys.stdout.split() if key[:5] != "core."]:
            self._off(f".git/config sets more than core.* ({', '.join(odd)})")
            return
        head = self._git("rev-parse", "--verify", "--quiet", "HEAD", quiet=(1,))
        self._commit_all("boot: instance baseline")
        if head is not None and head.returncode == 1 and not self._log(1):
            # An empty instance still needs a commit the first turn can restore to.
            self._commit("boot: instance baseline", "--allow-empty")
        # The isolated git never auto-gcs, so pack here, under ensure()'s lock.
        self._git(
            "-c",
            "gc.autoDetach=false",
            "-c",
            f"gc.auto={_GC_AUTO}",
            "gc",
            "--auto",
            "--quiet",
            timeout=GC_TIMEOUT,
        )

    def _commit_all(self, message: str) -> str | None:
        # One unaddable entry (a nested repo with no commit) must not stop the rest.
        self._git("add", "-A", "--ignore-errors")
        self._unstage_unsafe()
        return self._commit(message) if self._staged() else None

    def _off(self, problem: str) -> None:
        logger.error("instance history is off in %s: %s", self._root, problem)
        self.problem = problem
        self._enabled = False

    def _unstage_unsafe(self) -> None:
        # A .gitignore negation outranks info/exclude; command-line patterns don't.
        excludes = (f"--exclude={pattern}" for pattern in IGNORED)
        found = self._git("ls-files", "-z", "--cached", "--ignored", *excludes)
        paths = [p for p in found.stdout.split("\0") if p] if found else []
        # A nested repo is a gitlink; once tracked, git checks its status, which
        # runs that repo's own (shell-written) config.
        staged = self._git("ls-files", "-z", "--stage")
        for entry in staged.stdout.split("\0") if staged else ():
            mode, _, name = entry.partition("\t")
            if mode.startswith("160000 "):
                paths.append(name)
        if paths:
            self._git("--literal-pathspecs", "rm", "--cached", "-f", "-q", "--", *paths)

    def _staged(self) -> bool:
        diff = self._git("diff", "--cached", "--quiet", quiet=(1,))
        return diff is not None and diff.returncode == 1

    def _commit(self, message: str, *flags: str) -> str | None:
        done = self._git(*_AS_CHIEF, "commit", "--quiet", "-m", message, *flags)
        if done is None or done.returncode != 0:
            return None
        # The shell's own git status reads .git/index; the daemon never does.
        git_dir = self._root / ".git"
        try:
            shutil.copyfile(git_dir / _INDEX, git_dir / f"{_INDEX}.copy")
            os.replace(git_dir / f"{_INDEX}.copy", git_dir / "index")
        except OSError:
            logger.warning("could not copy the index for the shell's git status")
        sha = self._git("rev-parse", "--short", "HEAD")
        return sha.stdout.strip() if sha else None

    def _git(
        self, *args: str, quiet: tuple[int, ...] = (), timeout: float = GIT_TIMEOUT
    ) -> "subprocess.CompletedProcess[str] | None":
        """Run git in the instance, logging any failure.

        Args:
            *args: Arguments to ``git``.
            quiet: Non-zero exit codes that are answers, not failures.
            timeout: Seconds before git is abandoned.

        Returns:
            The completed process, or None when git could not run.
        """
        try:
            # The shell writes this directory, so it can't steer what git runs.
            done = run_git(
                self._root,
                *args,
                timeout=timeout,
                isolated=True,
                index=self._root.absolute() / ".git" / _INDEX,
            )
        except subprocess.TimeoutExpired:
            logger.exception("git %s timed out in %s", args, self._root)
            # Killed mid-write, it left locks that would stop every later git.
            clear_locks(self._root / ".git")
            return None
        except (OSError, subprocess.SubprocessError):
            logger.exception("git %s failed in %s", args, self._root)
            return None
        if done.returncode not in (0, *quiet):
            logger.warning("git %s: %s", args, done.stderr.strip())
        return done
