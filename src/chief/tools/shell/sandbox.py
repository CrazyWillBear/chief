"""Wall the agent's shells off from secrets, the network and chief's own files.

The daemon reads its keys itself; the shells it spawns for the agent run inside
an OS sandbox (``sandbox-exec`` on macOS, ``bwrap`` on Linux) that every child
inherits, whatever the gate has been told to allow. The walls:

- ``secrets/``, the blocked paths, the database with the in-flight record, and
  auto mode's decision records can't be read, written or moved out; for a chat
  that may not read the others, nor can what else holds their messages
  (macOS keeps names listable; Linux shows an empty read-only dir);
- for a chat with other people, the instance is closed but for what the chat's
  permissions give, and ``config.yaml``, the folders packages name as private (a
  vault, say, and its index) and the instance's git history are walled off too; the
  owner's own chats still reach them;
- no network, DNS included (a call the gate grants one runs in a second argv
  that drops only this wall);
- the code, installed packages and safety files are read-only, and the
  directories above them can't be renamed;
- the core secret env vars are stripped and chief's owner socket is blocked;
  macOS denies signals to other processes, Linux gives the shell its own pid
  space and hides the user's D-Bus and systemd sockets (sudo stops working,
  since bwrap sets no_new_privs).

With the sandbox off (``shell.sandbox: false``) or no working tool, the shell
still runs unsandboxed — the owner's call — and ``notice.SandboxNotice`` tells
the owner whenever that status changes. The daemon's instance git runs inside
these walls too (:func:`git_box`).
"""

import asyncio
import logging
import os
import secrets
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from chief import safebin
from chief.tools.nofollow import real_path
from chief.tools.shell.host import resolve_shell
from chief.tools.shell.walls import Walls, linux_args, macos_args

logger = logging.getLogger("chief.tools.shell.sandbox")

#: Set to ``1`` in every sandboxed shell, so tools can tell a hidden file from a
#: missing one (bwrap hides even the names under ``secrets/``).
SANDBOXED_ENV = "CHIEF_SANDBOXED"
#: Set where the shell can't see config.yaml: the one setting of it ``chief-pkg`` needs.
PACKAGES_DIR_ENV = "CHIEF_PACKAGES_DIR"
#: Where common tools keep logins and keys, hidden on every box. ``gh`` and
#: ``claude`` are left out: agents work through them.
LOGIN_DIRS = (
    "~/.ssh",
    "~/.gnupg",
    "~/.password-store",
    "~/.config/op",
    "~/.aws",
    "~/.azure",
    "~/.config/gcloud",
    "~/.kube",
    "~/.docker",
)
_PROBE_TIMEOUT_SECONDS = 5.0
_NO_MORE = Walls()
#: The one directory under ``.git`` a restore may write: its throwaway index.
RESTORE_DIR = "chief-restore"


def blocked_dirs(
    raw_paths: Sequence[str], unblocked: Sequence[str] = ()
) -> tuple[Path, ...]:
    """List the directories to hide: ``LOGIN_DIRS`` and ``shell.blocked_paths``.

    Folders only: bwrap can mask a single file only by pinning ``/dev/null``
    over it, and that pin stays on the *old* file when a program saves by
    writing a new copy and renaming it into place, so the shell would read the
    new one. A missing path is skipped too: neither tool can mask it.

    Args:
        raw_paths: The configured paths (``~`` expands).
        unblocked: Those to leave readable after all.

    Returns:
        The existing directories among them.
    """
    paths = {Path(raw).expanduser(): raw for raw in (*LOGIN_DIRS, *raw_paths)}
    for raw in unblocked:
        if paths.pop(Path(raw).expanduser(), None) is None:
            logger.warning("shell.unblocked_paths: %s is not a blocked folder", raw)
    dirs = []
    for path, raw in paths.items():
        if path.is_dir():
            dirs.append(path)
        elif path.exists():
            logger.warning("blocked folder %s is not a folder; skipped", raw)
        else:
            logger.info("blocked folder %s does not exist; skipped", raw)
    return tuple(dirs)


#: Run by ``sh`` outside the walls: ``<file>... -- <argv>...``. A deleted file is
#: made again, empty, and a link left in its place removed, before ``argv`` starts.
#: ``command -p``: never a program the shell could have planted on PATH.
_RESTORE_KEPT = """
while [ "$1" != -- ]; do
    [ -L "$1" ] && command -p rm -f -- "$1"
    [ -e "$1" ] || { command -p mkdir -p -- "${1%/*}" && (umask 077; : >>"$1"); }
    shift
done
shift
exec "$@"
"""


def sandbox_prefix(
    hidden: Sequence[Path],
    sockets: Sequence[Path] = (),
    strip_env: Sequence[str] = (),
    platform: str = sys.platform,
    which: Callable[[str], str | None] = safebin.which,
    *,
    read_only: Sequence[Path] = (),
    network: bool = False,
    apps: bool = False,
    writable: Sequence[Path] = (),
    closed: Path | None = None,
    shown: Sequence[Path] = (),
    env_set: Sequence[str] = (),
    keep: Sequence[Path] = (),
) -> tuple[str, ...]:
    """The argv prefix that runs a command inside the sandbox's walls.

    Args:
        hidden: Existing directories to hide.
        sockets: Unix sockets the shell must not connect to (chief's own
            owner socket); Linux also masks the user's D-Bus and systemd
            sockets so ``systemd-run --user`` can't run a command outside.
        strip_env: Environment variables holding secrets, removed first.
        platform: ``sys.platform`` value to pick the tool for.
        which: Looks a tool up on PATH; the default skips any copy the shell
            could have planted, since the wrapper itself runs unsandboxed.
        read_only: Existing paths the shell may read but not change.
        network: Drop the network walls, keeping every other one.
        apps: On a Mac, also let it make other apps act.
        writable: Existing paths inside ``read_only`` to leave writable.
        closed: A folder of which only ``shown`` is left (see :class:`Walls`).
        shown: Its entries to leave. One that is missing, is not inside it, or has
            a link above it is left out.
        env_set: ``NAME=value`` settings to start with.
        keep: Files in ``read_only`` made empty again at each start where they are
            gone: bwrap binds only what is there.

    Returns:
        The prefix, or ``()`` when this platform has no sandbox tool installed.
    """
    env = which("env")
    if env is None:
        return ()
    unset = [arg for name in strip_env for arg in ("-u", name)]
    # UV_NO_SYNC: uv rewrites a project's .venv before running in it, which
    # fails on the read-only code dir.
    mark = (env, *unset, f"{SANDBOXED_ENV}=1", "UV_NO_SYNC=1", *env_set)
    every = {real_path(p) for p in hidden}
    # Hiding a folder hides what is inside, and bwrap can't mount in a hidden one.
    real = sorted(p for p in every if every.isdisjoint(p.parents))
    walls = [real_path(p) for p in read_only]
    reopened = [real_path(p) for p in writable]
    shut = None if closed is None else real_path(closed)
    entries = {
        p
        for p in shown
        if shut is not None
        and p != shut
        and p.is_relative_to(shut)
        and os.path.lexists(p)
        # Through a link above it, it could be any other folder.
        and real_path(p.parent) == p.parent
    }
    view = sorted(p for p in entries if entries.isdisjoint(p.parents))
    if platform == "darwin" and (tool := which("sandbox-exec")):
        owned = [real_path(p) for p in sockets]
        args = macos_args(
            real,
            owned,
            walls,
            network=network,
            apps=apps,
            writable=reopened,
            closed=shut,
            shown=view,
        )
        return (*mark, tool, *args)
    if platform.startswith("linux") and (tool := which("bwrap")):
        args = linux_args(
            real,
            sockets,
            walls,
            network=network,
            writable=reopened,
            closed=shut,
            shown=view,
        )
        restore: tuple[str, ...] = ()
        if keep:
            files = (str(real_path(p.parent) / p.name) for p in keep)
            restore = ("/bin/sh", "-c", _RESTORE_KEPT, "sh", *files, "--")
        return (*mark, *restore, tool, *args, "--")
    return ()


@dataclass(frozen=True)
class GitBox:
    """The argv prefixes the daemon's instance git runs in; ``()`` runs it bare.

    ``commit`` is for every call but a restore: the instance is read-only except
    ``.git``. ``restore`` leaves the worktree writable, outside the walls, and
    of ``.git`` only :data:`RESTORE_DIR`.
    """

    commit: tuple[str, ...] = ()
    restore: tuple[str, ...] = ()


def git_box(
    root: Path,
    hidden: Sequence[Path],
    sockets: Sequence[Path],
    strip_env: Sequence[str],
    read_only: Sequence[Path],
    keep: Sequence[Path] = (),
) -> GitBox:
    """Wall the daemon's git off the way the shell is.

    Args:
        root: The instance dir.
        hidden: Directories to hide.
        sockets: Unix sockets git must not connect to.
        strip_env: Secret-bearing environment variables to drop.
        read_only: The shell's read-only paths, the instance's ``.git`` included.
        keep: As in :func:`sandbox_prefix`.

    Returns:
        The two prefixes; bare when ``root`` has no ``.git`` directory of its
        own (instance history stays off then).
    """
    git_dir = root / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        return GitBox()
    walls = tuple(p for p in read_only if real_path(p) != real_path(git_dir))
    prefix = partial(sandbox_prefix, hidden, sockets, strip_env, keep=keep)
    return GitBox(
        commit=prefix(read_only=(*walls, root), writable=(git_dir,)),
        # A restore writes where a swapped link leads, and the daemon trusts .git.
        restore=prefix(read_only=(*walls, git_dir), writable=(git_dir / RESTORE_DIR,)),
    )


@dataclass(frozen=True)
class Sandbox:
    """The shell argv to spawn, and why it is unsandboxed (None = sandboxed).

    ``network_argv`` is the same sandbox with a network, and other apps in reach, for
    a call the gate granted them; ``internet_argv`` has the network alone, for a chat
    whose permissions give it. Both are None when unsandboxed. ``git`` is bare then
    too. ``wrapper`` is the offline prefix alone, with walls of its own, for the
    daemon's git in an owner's repo; ``()`` when unsandboxed. Those named ``own_`` are
    for a chat that may not read the others; None when unsandboxed. ``guest_walls``
    builds the same set again for a chat with other people, with what it is walled off
    from added; None when unsandboxed.
    """

    argv: tuple[str, ...]
    problem: str | None
    network_argv: tuple[str, ...] | None = None
    git: GitBox = GitBox()
    wrapper: tuple[str, ...] = ()
    own_argv: tuple[str, ...] | None = None
    own_network_argv: tuple[str, ...] | None = None
    internet_argv: tuple[str, ...] | None = None
    own_internet_argv: tuple[str, ...] | None = None
    guest_walls: "Callable[[Walls], Sandbox] | None" = None


def build_sandbox(
    argv: tuple[str, ...],
    secrets_dir: Path,
    blocked: Sequence[Path],
    *,
    enabled: bool,
    prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] = sandbox_prefix,
    network_prefix: Callable[[tuple[Path, ...]], tuple[str, ...]] | None = None,
) -> Sandbox:
    """Wrap a shell argv in the sandbox, after proving it hides ``secrets/``.

    The probe plants a canary in ``secrets_dir`` and reads it through the
    wrapper: the wrapper must start (bwrap can be installed yet unusable) *and*
    the read must fail, so a rule that silently stops matching is caught.

    Args:
        argv: The bare shell argv.
        secrets_dir: Always hidden; created (0700) if missing.
        blocked: More directories to hide (see :func:`blocked_dirs`).
        enabled: ``shell.sandbox``; False runs bare, reported as a problem.
        prefix: Builds the wrapper for the hidden dirs (tests override it).
        network_prefix: Builds the wrapper with a network; None for none.

    Returns:
        The sandboxed argv, or the bare argv plus the reason.
    """
    if not enabled:
        return Sandbox(argv, "turned off (shell.sandbox: false)")
    secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    wrapper = prefix((secrets_dir, *blocked))
    if not wrapper:
        return Sandbox(argv, "no sandbox tool (sandbox-exec on macOS, bwrap on Linux)")
    canary = secrets_dir / ".sandbox-canary"
    token = secrets.token_hex(8)
    try:
        canary.write_text(token)
        probe = subprocess.run(
            [*wrapper, "/bin/sh", "-c", 'cat "$0" 2>/dev/null; exit 0', str(canary)],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Sandbox(argv, f"sandbox failed to start: {exc}")
    finally:
        canary.unlink(missing_ok=True)
    if probe.returncode != 0:
        reason = probe.stderr.decode(errors="replace").strip() or "no output"
        return Sandbox(argv, f"sandbox failed to start: {reason}")
    if token in probe.stdout.decode(errors="replace"):
        return Sandbox(argv, "sandbox starts but does not hide secrets/")
    online = network_prefix((secrets_dir, *blocked)) if network_prefix else ()
    network_argv = (*online, *argv) if online else None
    return Sandbox((*wrapper, *argv), None, network_argv, wrapper=wrapper)


async def probe_sandbox(
    secrets_dir: Path,
    blocked: Sequence[Path],
    sockets: Sequence[Path],
    strip_env: Sequence[str],
    enabled: bool,
    read_only: Sequence[Path] = (),
    instance: Path | None = None,
    private: Sequence[Path] = (),
    repo_walls: Walls = _NO_MORE,
    keep: Sequence[Path] = (),
) -> Sandbox:
    """Build the sandbox for this host's shell at boot, off the event loop.

    Args:
        secrets_dir: Always hidden.
        blocked: ``shell.blocked_paths``, expanded by :func:`blocked_dirs`.
        sockets: Sockets the shell may not connect to.
        strip_env: Secret-bearing environment variables to drop.
        enabled: ``shell.sandbox``.
        read_only: Paths the shell may not change.
        instance: The instance dir, to box its git in the same walls.
        private: More to hide, from the chats that may not read the others.
        repo_walls: More ``wrapper`` is walled off from.
        keep: As in :func:`sandbox_prefix`.

    Returns:
        The shell argv to spawn and why it is unsandboxed, if it is.
    """

    def prefix(
        hidden: tuple[Path, ...],
        network: bool = False,
        apps: bool = False,
        walls: Walls = _NO_MORE,
        *,
        every_chat: bool = False,
    ) -> tuple[str, ...]:
        return sandbox_prefix(
            hidden,
            sockets,
            strip_env,
            read_only=(*read_only, *walls.read_only),
            network=network,
            apps=apps,
            closed=walls.closed,
            shown=(*walls.shown, *(walls.shown_to_all if every_chat else ())),
            env_set=walls.env,
            keep=keep,
        )

    sandbox = await asyncio.to_thread(
        build_sandbox,
        resolve_shell(),
        secrets_dir,
        blocked,
        enabled=enabled,
        prefix=prefix,
        network_prefix=partial(prefix, network=True, apps=True),
    )
    if sandbox.problem is not None:
        return sandbox
    hidden = (secrets_dir, *blocked)
    shell = resolve_shell()

    def shells(walls: Walls = _NO_MORE) -> Sandbox:
        walled = (*hidden, *walls.hidden)
        wide = partial(prefix, walled, walls=walls, every_chat=True)
        own = partial(prefix, (*walled, *private), walls=walls)
        return Sandbox(
            argv=(*wide(), *shell),
            problem=None,
            network_argv=(*wide(network=True, apps=True), *shell),
            internet_argv=(*wide(network=True), *shell),
            own_argv=(*own(), *shell),
            own_network_argv=(*own(network=True, apps=True), *shell),
            own_internet_argv=(*own(network=True), *shell),
        )

    wrapper = prefix(hidden, walls=repo_walls)
    sandbox = replace(shells(), wrapper=wrapper, guest_walls=shells)
    if instance is None:
        return sandbox
    box = git_box(instance, hidden, sockets, strip_env, read_only, keep)
    return replace(sandbox, git=box)
