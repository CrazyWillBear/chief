"""The instance is a git repo: one commit per turn that changed it, restorable.

Only the instance, never the code checkout — see :class:`InstanceHistory`.
"""

import asyncio
import logging
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from chief.gitrun import run_git
from chief.home import code_dir
from chief.instance_repo import (
    clear_locks,
    drop_restore_index,
    exclude_ignored,
    publish_index,
    restore_index,
    unstage_unsafe,
    untrusted,
    wall_paths,
)
from chief.tools.shell.sandbox import GitBox

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 30.0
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

    def __init__(
        self, root: Path, walls: Sequence[Path] = (), box: GitBox | None = None
    ) -> None:
        """Bind to an instance directory.

        Args:
            root: The instance. If it is the code checkout or inside it, every
                method does nothing: the daemon must never commit into code.
            walls: What the shell may not change; rollback never restores it.
            box: The sandbox git runs in; the default runs it bare.
        """
        self._root = root
        self._lock = asyncio.Lock()
        self._enabled = not root.resolve().is_relative_to(code_dir())
        #: Why history turned itself off at boot, for the owner.
        self.problem: str | None = None
        self._walls = wall_paths(root, walls)
        self._box = box or GitBox()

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
        source = f"{found.stdout.strip()}^"
        paths = (
            path or ".",
            # Defense in depth: a forged commit can't write behind the walls.
            *(f":(exclude,literal,icase){wall}" for wall in self._walls),
        )
        restored = self._restore_worktree(source, paths)
        if restored is None or restored.returncode != 0:
            reason = restored.stderr.strip() if restored else "git failed"
            return f"error: could not restore: {reason}"
        # The restore's index is thrown away; stage the same paths in our own.
        staged = self._git("reset", "--quiet", source, "--", *paths)
        if staged is None or staged.returncode != 0:
            return "error: restored the files but could not commit them"
        unstage_unsafe(self._git)
        if not self._staged():
            return "nothing to restore"
        what = path or "instance"
        if self._commit(f"rollback: {what} to before {commit}") is None:
            return "error: restored the files but could not commit them"
        return f"restored {path or 'the instance'} to before {commit}"

    def _restore_worktree(
        self, source: str, paths: Sequence[str]
    ) -> "subprocess.CompletedProcess[str] | None":
        """Write ``paths`` as of ``source`` into the worktree."""
        git_dir = self._root / ".git"
        try:
            with restore_index(git_dir, git_dir / _INDEX) as index:
                # --staged with --worktree also deletes what the source lacks.
                return self._git(
                    "restore",
                    f"--source={source}",
                    "--staged",
                    "--worktree",
                    "--",
                    *paths,
                    restore_to=index,
                )
        except OSError:
            logger.exception("could not set up a restore in %s", self._root)
            return None

    def _ensure(self) -> None:
        try:
            # A killed restore's leftovers, which may hold links.
            drop_restore_index(self._root / ".git")
            # A link may lead where the shell can write.
            if problem := untrusted(self._root / ".git"):
                self._off(problem)
                return
            clear_locks(self._root / ".git")  # only this process writes it
            # The walls pre-create an empty .git, so check HEAD.
            if not (self._root / ".git" / "HEAD").exists():
                self._git("init", "--quiet")
            exclude_ignored(self._root / ".git")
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

    def _commit_all(self, message: str) -> str | None:
        # One unaddable entry (a nested repo with no commit) must not stop the rest.
        self._git("add", "-A", "--ignore-errors")
        unstage_unsafe(self._git)
        return self._commit(message) if self._staged() else None

    def _off(self, problem: str) -> None:
        logger.error("instance history is off in %s: %s", self._root, problem)
        self.problem = problem
        self._enabled = False

    def _staged(self) -> bool:
        diff = self._git("diff", "--cached", "--quiet", quiet=(1,))
        return diff is not None and diff.returncode == 1

    def _commit(self, message: str, *flags: str) -> str | None:
        done = self._git(*_AS_CHIEF, "commit", "--quiet", "-m", message, *flags)
        if done is None or done.returncode != 0:
            return None
        publish_index(self._root / ".git", self._root / ".git" / _INDEX)
        sha = self._git("rev-parse", "--short", "HEAD")
        return sha.stdout.strip() if sha else None

    def _git(
        self,
        *args: str,
        quiet: tuple[int, ...] = (),
        restore_to: Path | None = None,
    ) -> "subprocess.CompletedProcess[str] | None":
        """Run git in the instance, logging any failure.

        Args:
            *args: Arguments to ``git``.
            quiet: Non-zero exit codes that are answers, not failures.
            restore_to: A restore's index: run where the worktree is writable.

        Returns:
            The completed process, or None when git could not run.
        """
        try:
            # Boxed like the shell: secrets hidden, walls read-only.
            own = self._root.absolute() / ".git" / _INDEX
            done = run_git(
                self._root,
                *args,
                timeout=GIT_TIMEOUT,
                isolated=True,
                index=restore_to.absolute() if restore_to else own,
                wrap=self._box.restore if restore_to else self._box.commit,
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
