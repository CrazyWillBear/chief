"""What only the owner may change on this box: the shell's walls and the floor.

The sandboxed shell runs ungated, so whatever could widen what runs unasked
(safety settings, the audit trail, code the daemon runs outside the sandbox) is
read-only to it (:func:`prepare_read_only`), and a file-tool write to the same paths
is on the gate's floor (:func:`core_rules`). The database, the in-flight record and
auto mode's records are hidden from the shell and the file tools altogether
(:func:`prepare_hidden`), and what else holds messages from the chats that may not
read the others (:func:`private_paths`).
"""

import contextlib
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.audit import AUDIT_NAME
from chief.boot.hooks import package_private_folders, serverless_packages
from chief.boot.monitors import PHOTOS_DIR
from chief.config import Config
from chief.config_history import HISTORY_DIR
from chief.contacts import CONTACTS_NAME
from chief.decision_records import DECISIONS_DIR
from chief.frontmatter import definition_files
from chief.gate_rules import CoreRules
from chief.gate_store import APPROVED_NAME, save_approved
from chief.handover import LOCK, STATE
from chief.home import code_dir
from chief.install.update_guard import update_lock_file
from chief.instance_lock import AlreadyRunning, acquire_instance_lock
from chief.mcpclient.config import arguments, names_path, start_dir
from chief.persistence.session_dirs import SESSIONS_DIR
from chief.persistence.state_dir import state_dir
from chief.pkg import CLONED_PACKAGES_DIR, is_safe_package_name
from chief.pkg.env import PACKAGE_ENVS_DIR
from chief.pkg.loader import PackageLibrary
from chief.pkg.sync import lock_of
from chief.policy import normalize_handle
from chief.private_file import write_private
from chief.registry_apply import INSTALLED_REGISTRY, load_installed
from chief.squads.instructions import SQUADS_DIR
from chief.squads.shared import SHARED_DIR
from chief.squads.worktrees import WORKTREES_DIR
from chief.tools.files import Reach, is_within
from chief.tools.nofollow import real_path
from chief.tools.shell.sandbox import PACKAGES_DIR_ENV
from chief.tools.shell.walls import Walls

logger = logging.getLogger(__name__)

#: auto-tool-approval's data dir: its modes file turns auto mode on.
_AUTO_MODE_STATE = Path("data/hooks/auto-tool-approval")
#: Where the watchers package's scripts remember what they have seen.
_WATCHER_STATE = Path("data/watcher-state")


def prepare_read_only(
    config: Config, root: Path, notices: list[str] | None = None
) -> tuple[Path, ...]:
    """List what the sandboxed shell may not change, creating what is missing.

    Args:
        config: Supplies the classifiers, packages, data and skills dirs and
            the MCP servers.
        root: The instance dir.
        notices: Gets what the owner should be told of.

    Returns:
        The code dir, config.yaml, the classifiers, the agents, the package dirs, the
        "always allow" file, Soul.md, the global Instructions.md, the config
        history's dir, the audit log, the install registry, auto mode's state,
        the sessions dir, the state dir (database and in-flight record), the
        instance's git repo (only the daemon writes it), and the code the daemon
        runs unsandboxed, each one existing. A symlink at ``squads/``,
        ``data/memory``, the agents dir, the "always allow" file, Soul.md or the global
        Instructions.md is removed, its target left as it is. Soul.md or the global
        Instructions.md or an agent file with a second hard link is replaced by a
        copy.
    """
    squads = root / SQUADS_DIR
    if squads.is_symlink():
        # A release without this folder left the name to the shell, so a link may be
        # planted. Unlinked, not refused: the shell must not be able to stop boot.
        logger.warning("%s was a symlink; removed the link", squads)
        squads.unlink()
    # Soul and the global Instructions are in one, the agents in the other, and a
    # link would let the shell swap the folder under them.
    for name, held in (
        (INSTRUCTIONS_PATH.parent, "notes"),
        (config.agents_dir, "agents"),
    ):
        _unlink_folder(root, name, held, notices)
    # A path that doesn't exist can't be walled off, and the shell could then
    # create it itself, so these are made before the first shell starts.
    directories = (
        root / config.classifiers_dir,
        # Only a suggestion the owner approves, or the owner, changes an agent.
        root / config.agents_dir,
        root / CLONED_PACKAGES_DIR,
        root / "packages",
        # The owner copies config.yaml back from what this holds.
        root / config.db_path.parent / HISTORY_DIR,
        root / _AUTO_MODE_STATE,
        # Each thread's Settings.yaml and Instructions.md: owner-only to the shell.
        root / SESSIONS_DIR,
        # Each squad's Instructions.md, which its members' prompts carry.
        squads,
        # The whole folder: sqlite would replay a journal planted beside the db.
        root / state_dir(config.db_path),
        # The same one, unless ``db_path`` is elsewhere.
        root / STATE,
    )
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    approved = root / config.db_path.parent / APPROVED_NAME
    if approved.is_symlink():
        logger.warning("%s was a symlink; removed the link", approved)
        approved.unlink()
    if not approved.exists():
        save_approved(set(), approved)
    audit = root / config.db_path.parent / AUDIT_NAME
    audit.touch()
    # Soul and the global Instructions, which every prompt carries: only a
    # suggestion the owner approves, or the owner, changes them. Seeding has run,
    # so one still missing is made empty, which reads as none.
    prompt_files = (root / SOUL_PATH, root / INSTRUCTIONS_PATH)
    for prompt_file in prompt_files:
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        if prompt_file.is_symlink():
            # Never read through; a link would let the shell replace it.
            logger.warning("%s was a symlink; removed the link", prompt_file)
            prompt_file.unlink()
        if not os.path.lexists(prompt_file):
            prompt_file.touch(mode=0o600)
        _unshare(prompt_file)
    for agent in definition_files(root / config.agents_dir):
        _unshare(agent)
    registry = root / INSTALLED_REGISTRY
    if not registry.exists():
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text("{}\n")
    paths = [
        code_dir(),
        *dict.fromkeys(directories),
        *prompt_files,
        approved,
        audit,
        registry,
    ]
    # A .git file is walled as it is (instance history stays off then).
    git_dir = root / ".git"
    # lexists: mkdir on a dangling link would raise (history turns itself off).
    if not os.path.lexists(git_dir) and not root.resolve().is_relative_to(code_dir()):
        git_dir.mkdir()
    paths += [git_dir] if git_dir.exists() else []
    paths += _unsandboxed_code(config, root)
    if (packages := root / config.packages_dir).exists():
        paths.append(packages)
    config_path = root / "config.yaml"
    if config_path.exists():
        paths.append(config_path)
    else:
        logger.warning("%s is missing; the shell can create it", config_path)
    return tuple(paths)


def _unlink_folder(
    root: Path, name: Path, held: str, notices: list[str] | None
) -> None:
    """Remove a symlink in place of one of the instance's folders, and tell of it."""
    folder = root / name
    if not folder.is_symlink():
        return
    target = json.dumps(str(real_path(folder)), ensure_ascii=False)
    logger.warning("%s was a symlink to %s; removed the link", folder, target)
    folder.unlink()
    folder.mkdir()
    if notices is not None:
        notices.append(
            f"{name} was a link to {target}. I removed the link, left that folder as "
            f"it was and made a real folder in its place. Copy your {held} back from "
            "there."
        )


def _unshare(path: Path) -> None:
    """Give a file with a second name a copy of its own, whole or not at all."""
    found = path.lstat()
    # A folder has several links too.
    if not stat.S_ISREG(found.st_mode) or found.st_nlink == 1:
        return
    logger.warning("%s had a second name; made a copy of its own", path)
    path.chmod(0o600)  # a mode without read must not stop boot
    write_private(path, path.read_bytes(), 0o600, follow_link=False)


def prepare_hidden(config: Config, root: Path) -> tuple[Path, ...]:
    """Make what neither the shell nor the file tools may read or write.

    Args:
        config: Supplies the database path.
        root: The instance dir.

    Returns:
        auto mode's decision records folder, closed to other users; the state dir,
        since a query left open there holds up the daemon's saves, and a chat's
        permissions say whose messages it may read (``chief.chat_history``); and the
        locks of chief, the update and the packages clone: whoever can open one can
        take it, and keep chief from starting or updating.
    """
    # Made now: only an existing folder can be masked.
    records = root / DECISIONS_DIR
    records.mkdir(mode=0o700, parents=True, exist_ok=True)
    records.chmod(0o700)
    states = dict.fromkeys((root / state_dir(config.db_path), root / STATE))
    for folder in states:
        folder.mkdir(parents=True, exist_ok=True)
    clone_lock = lock_of(root / CLONED_PACKAGES_DIR)
    with contextlib.suppress(AlreadyRunning):  # then it is there
        acquire_instance_lock(clone_lock).close()
    locks = (root / LOCK, update_lock_file(code_dir()), clone_lock)
    return (records, *states, *(lock for lock in locks if lock and lock.exists()))


def private_paths(config: Config, root: Path) -> tuple[Path, ...]:
    """List what holds messages of more than one chat, besides the database.

    Args:
        config: Supplies the data dir and the Messages databases.
        root: The instance dir.

    Returns:
        The instance's git history, whose older commits quote messages; the audit
        log, with every call's arguments; chief's own log (or the journal), with
        those of failed calls; the owner's photos; and on a Mac, Messages' own files.
    """
    data = root / config.db_path.parent
    paths = [root / ".git", data / AUDIT_NAME, root / "data/chief.log"]
    paths.append(data / PHOTOS_DIR)
    (data / PHOTOS_DIR).mkdir(parents=True, exist_ok=True)
    for store in (config.imessage_db_path, config.imessage_owner_db_path):
        if store is not None:
            folder = store.expanduser().parent
            # Its journal and the photos are beside it. Any other folder may hold more.
            paths.append(folder if folder.name == "Messages" else store.expanduser())
    if sys.platform.startswith("linux"):
        # As a service chief logs there, and an account can read its own journal.
        paths += [Path("/var/log/journal"), Path("/run/log/journal")]
    # A Mac hides by name, so also what is made later; Linux needs it to be there.
    return tuple(p for p in paths if p.exists() or sys.platform == "darwin")


def guest_private(config: Config, root: Path) -> tuple[Path, ...]:
    """List what no chat with other people opens, whatever its permissions, as of now.

    Its file tools refuse these and its shell hides them.

    Args:
        config: Supplies the data and packages dirs.
        root: The instance dir.

    Returns:
        config.yaml, the copies of it, and the packages' private folders, the data
        of those that run MCP servers among them.
    """
    home = real_path(root)
    copies = (home / name for name in os.listdir(home) if _copies_config(name))
    history = home / config.db_path.parent / HISTORY_DIR
    return tuple(
        dict.fromkeys(
            (
                home / "config.yaml",
                *copies,
                history,
                *package_private_folders(config, root),
            )
        )
    )


def _copies_config(name: str) -> bool:
    # config.yaml itself, and what an editor or a write leaves beside it.
    return "config.yaml" in name


def guest_walls(config: Config, root: Path, reach: Reach) -> Walls:
    """Say what the shell of a chat with other people is walled off from, as of now.

    Of the instance, one that reaches only its own folders sees those, its squad's
    shared folder and what commands run from; one that reaches any file sees all but
    what is private. What turns up in the instance's top folder later is not seen.

    It only reads the skills and agent definitions, which the daemon loads, and its
    squad's shared folder, as its file tools do.

    Args:
        config: Supplies the data, package, skill, agent and classifier dirs.
        root: The instance dir.
        reach: What the chat's file tools reach, its private folders included.

    Returns:
        The walls, beyond those of every chat's shell.
    """
    home = real_path(root)
    git = root / ".git"
    # Its history holds what a private folder held. Linux can't hide what isn't
    # there: bwrap would make it.
    history = (git,) if git.exists() or sys.platform == "darwin" else ()
    hidden = (*history, *reach.private)
    # Told here, as config.yaml is hidden from it.
    env = (f"{PACKAGES_DIR_ENV}={config.packages_dir}",)
    # The classifiers are read-only to every shell.
    unwritten = (home / config.skills_dir, home / config.agents_dir, *reach.shared)
    # Only what is there can be bound.
    kept = tuple(path for path in unwritten if path.exists())
    if reach.anywhere:
        entries = (home / n for n in os.listdir(home) if not _copies_config(n))
        return Walls(hidden, home, tuple(entries), env=env, read_only=kept)
    data = home / config.db_path.parent
    private = _others_places(config, home)
    # A link in their place can lead outside the instance, as can db_path.
    outside = (real_path(path) for path in private)
    hidden += tuple(p for p in outside if not p.is_relative_to(home) and p.exists())
    # A folder of its own is never one reached through a link.
    own = (p for p in (*reach.own, *reach.shared) if real_path(p) == p)
    return Walls(
        hidden,
        home,
        (*own, *_command_paths(config, home, private)),
        # Hidden again from a chat that may not read the others (private_paths).
        (data / AUDIT_NAME, home / "data/chief.log"),
        env,
        kept,
    )


def _others_places(config: Config, home: Path) -> tuple[Path, ...]:
    """Where the owner's and other chats' files are kept."""
    data = home / config.db_path.parent
    names = (
        SESSIONS_DIR,
        SHARED_DIR,
        SQUADS_DIR,
        WORKTREES_DIR,
        INSTRUCTIONS_PATH.parent,
        _AUTO_MODE_STATE.parent,
    )
    kept = (CONTACTS_NAME, PHOTOS_DIR, HISTORY_DIR)
    return (*(home / name for name in names), *(data / name for name in kept))


def _command_paths(config: Config, home: Path, private: Sequence[Path]) -> list[Path]:
    """The instance paths a command in a chat's shell runs from."""
    installed = load_installed(home / INSTALLED_REGISTRY)
    if "watchers" in installed:  # its scripts keep their place here
        with contextlib.suppress(OSError):
            (home / _WATCHER_STATE).mkdir(parents=True, exist_ok=True)
    names = (
        config.skills_dir,
        config.agents_dir,
        config.classifiers_dir,
        config.packages_dir,
        PACKAGE_ENVS_DIR,
        CLONED_PACKAGES_DIR,
        INSTALLED_REGISTRY,
        _WATCHER_STATE,
    )
    found = [*(home / name for name in names), *_command_data(config, home)]
    # One that is, or holds, a place of another's is left out: a package may be
    # named "memory", say.
    return [
        path
        for path in found
        if not is_within(path, private)
        and not any(is_within(other, (path,)) for other in private)
    ]


def _command_data(config: Config, home: Path) -> list[Path]:
    """The package data dirs commands see: none the daemon runs a server from."""
    library = PackageLibrary((home / config.packages_dir, home / CLONED_PACKAGES_DIR))
    # Such a folder holds what the server keeps, a browser's logins say.
    serverless = serverless_packages(library.scan())
    return [path for path in _package_data(home) if path.name in serverless]


def _unsandboxed_code(config: Config, root: Path) -> list[Path]:
    """The instance paths holding code the daemon runs outside the sandbox."""
    # The memory store stays writable, and secrets/ is already hidden whole.
    spared = (root / INSTRUCTIONS_PATH.parent, root / "secrets")
    found = [*_package_data(root), *_server_paths(config, root)]
    return [path for path in found if not is_within(path, spared)]


def _package_data(root: Path) -> list[Path]:
    """Each installed package's ``data/<name>``, where it keeps what it runs."""
    found = []
    for name in map(str, load_installed(root / INSTALLED_REGISTRY)):
        if not is_safe_package_name(name):
            continue
        folder = root / "data" / name
        try:
            folder.mkdir(exist_ok=True)  # made now so the shell can't make it
        except OSError:
            # A file or a dangling link is in the way; boot goes on without it.
            logger.warning("cannot wall off %s", folder, exc_info=True)
            continue
        found.append(folder)
    return found


def needs_walls(
    entry: Mapping[str, Any], config: Config, root: Path, read_only: tuple[Path, ...]
) -> bool:
    """Say whether a server's entry runs code of the instance the shell can change.

    It does if it starts in a folder of the instance the shell can write, names one in
    its ``env``, or names a file there that a start would make read-only to the shell.
    One that is not there yet counts, as the shell could be the one to write it.

    Args:
        entry: The server's raw config mapping.
        config: Supplies the dirs that are never walled whole.
        root: The instance dir.
        read_only: What the shell already can't change.

    Returns:
        True if it does.
    """
    home = real_path(root)
    shared = _shared_dirs(config, home)
    command, cwd = entry.get("command"), entry.get("cwd")
    words = command if isinstance(command, list) else []
    base = real_path(start_dir(words, cwd, home))
    # Started in a folder the shell can write, a server can load code by a bare name,
    # so only a start of chief, which walls off what it names, may run it.
    if words and base.is_relative_to(home) and not is_within(base, read_only):
        return True
    # An env value can point a program at code too (a module path, a tool's home),
    # whatever the variable is called. The shell can't see into secrets/.
    env, walled = entry.get("env"), (*read_only, home / "secrets")
    # The instance written anywhere in one, as an option's value is, but for secrets/.
    spelled = "|".join(map(re.escape, {str(root), str(home)}))
    inside = re.compile(rf"(?:{spelled})(?![\w.-])(?!/secrets(?![\w.-]))")
    for value in env.values() if words and isinstance(env, Mapping) else ():
        if inside.search(str(value)):
            return True
        for piece in filter(None, str(value).split(os.pathsep)):
            place = real_path(base / piece)
            if place.is_relative_to(home) and not is_within(place, walled):
                return True
    named = []
    for word in arguments(words):
        path = base / word
        if os.path.exists(path) or names_path(word):
            named.append(path)
    for path in map(real_path, named):
        for part in (path, path.parent) if path.is_file() else (path,):
            if part not in shared and part.is_relative_to(home):
                if not is_within(part, read_only):
                    return True
    return False


def _shared_dirs(config: Config, home: Path) -> set[Path]:
    """The dirs that, walled whole, would take housekeeping or the data dir along."""
    return {
        home,
        home / "data",
        real_path(home / config.skills_dir),
        real_path(home / config.agents_dir),
    }


def _server_paths(config: Config, root: Path) -> list[Path]:
    """What inside the instance an MCP server's ``command`` or ``cwd`` names."""
    home = real_path(root)
    shared = _shared_dirs(config, home)
    found: list[Path] = []
    for entry in config.mcp_servers.values():
        command, cwd = entry.get("command"), entry.get("cwd")
        words = command if isinstance(command, list) else []
        base = start_dir(words, cwd, home)
        for named in [base, *(base / word for word in arguments(words))]:
            if not os.path.exists(named):  # False, not an error, on a junk arg
                continue
            path = real_path(named)
            if path in shared or not path.is_relative_to(home):
                continue
            found.append(path)
            # A script imports from its own directory.
            if path.is_file() and path.parent not in shared:
                found.append(path.parent)
    return found


def core_rules(
    config: Config,
    root: Path,
    read_only: tuple[Path, ...],
    blocked: Sequence[Path],
    *,
    shell_offline: bool,
    mcp_servers: Mapping[str, str],
) -> CoreRules:
    """Build the gate's core rules for this box.

    Args:
        config: Supplies ``gate.always_ask``, the owner handles and the dirs.
        root: The instance dir.
        read_only: The shell's read-only paths; writing one is owner-only too.
        blocked: ``shell.blocked_paths`` dirs.
        shell_offline: Whether the shell is sandboxed off the network.
        mcp_servers: Each MCP tool's server name, filled after boot (live).

    Returns:
        The rules.
    """
    sessions = root / SESSIONS_DIR
    return CoreRules(
        instance=root,
        # config.yaml and packages_dir even when missing at boot. The sessions dir
        # is walled from the shell whole, but the gate floors only each session's
        # two files (``sessions``); its other files are judged.
        floor_paths=(
            *(path for path in read_only if path != sessions),
            root / "config.yaml",
            root / config.packages_dir,
        ),
        # The agent must not grant itself MCP tools or rewrite its instructions.
        sessions=sessions,
        prompt_files=(root / SOUL_PATH, root / INSTRUCTIONS_PATH),
        # Memory, skills and contacts; schedules, sessions and monitors have
        # their own tools. Anything else is judged.
        housekeeping=(
            root / config.skills_dir,
            root / INSTRUCTIONS_PATH.parent,
            root / config.db_path.parent / CONTACTS_NAME,
        ),
        private=(root / "secrets", *blocked, root / ".git"),
        always_ask=frozenset(config.gate_always_ask),
        owner_handles=frozenset(
            normalize_handle(h) for h in config.imessage_owner_handles if h.strip()
        ),
        shell_offline=shell_offline,
        mcp_servers=mcp_servers,
    )
