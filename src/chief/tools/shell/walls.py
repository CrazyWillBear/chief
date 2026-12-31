"""The arguments that build the shell sandbox's walls, per platform tool.

All paths come in already resolved, except the sockets ``bwrap`` masks by name.
"""

import os
from collections.abc import Sequence
from pathlib import Path

#: Host daemons that resolve names for whoever can reach their socket, so a
#: shell with no network of its own could still send data out in DNS lookups.
SYSTEM_RESOLVERS = (
    Path("/run/systemd/resolve"),
    Path("/run/dbus/system_bus_socket"),
    Path("/run/nscd/socket"),
)


def renamable_ancestors(walled: Sequence[Path]) -> list[Path]:
    """The directories that could be renamed to get around a wall.

    Args:
        walled: Resolved paths the shell may not change or may not read.

    Returns:
        Their ancestors whose parent is writable, shallowest first, leaving out
        any already inside a walled path.
    """
    walls = set(walled)
    ancestors = {ancestor for wall in walls for ancestor in wall.parents}
    found = [
        ancestor
        for ancestor in ancestors
        if ancestor.parent != ancestor
        and os.access(ancestor.parent, os.W_OK)
        and walls.isdisjoint((ancestor, *ancestor.parents))
    ]
    return sorted(found, key=lambda p: (len(p.parts), p))


def macos_args(
    hidden: Sequence[Path],
    sockets: Sequence[Path],
    read_only: Sequence[Path],
    *,
    network: bool = False,
    apps: bool = False,
    writable: Sequence[Path] = (),
) -> list[str]:
    """sandbox-exec params and profile.

    Args:
        hidden: Directories and files to make unreadable.
        sockets: Unix sockets to deny connecting to.
        read_only: Paths to make unwritable.
        network: Leave the network open; the sockets stay denied.
        apps: Let it make other apps act.
        writable: Paths inside ``read_only`` to make writable again.

    Returns:
        The arguments following ``sandbox-exec``.
    """
    ancestors = renamable_ancestors([*read_only, *hidden])
    named = (
        ("P", hidden),
        ("S", sockets),
        ("R", read_only),
        ("A", ancestors),
        ("W", writable),
    )
    params = [
        arg
        for prefix, paths in named
        for i, p in enumerate(paths)
        for arg in ("-D", f"{prefix}{i}={p}")
    ]
    subpaths = " ".join(f'(subpath (param "P{i}"))' for i in range(len(hidden)))
    # By path, so moving, hardlinking, or cloning a key out (giving it a path
    # outside the rule) must be denied too, not just reading it.
    profile = (
        "(version 1)(allow default)"
        f"(deny file-read-data file-write* file-link file-clone {subpaths})"
        "(deny signal (target others))"
        # A debugger reads and changes the process it attaches to. The shell's own
        # programs may still be debugged.
        "(deny mach-priv-task-port (target others))"
        "(allow mach-priv-task-port (target same-sandbox))"
        # The arguments and environment of other processes. macOS refuses the read
        # only when both are denied, and a (target others) here does nothing.
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
        "(deny process-info-pidinfo)"
        "(allow process-info-pidinfo (target same-sandbox))"
        # launchd runs a job outside the walls (launchctl submit/bootstrap), as
        # systemd-run does on Linux; no grant reopens it.
        "(deny job-creation)"
    )
    # file-link too: a hard link made outside the path would write the same file.
    for i in range(len(read_only)):
        profile += f'(deny file-write* file-link (subpath (param "R{i}")))'
    # The last matching rule wins, so these reopen what the ones above deny.
    for i in range(len(writable)):
        profile += f'(allow file-write* file-link (subpath (param "W{i}")))'
    # literal, not subpath: the directory itself can't be renamed or removed,
    # while files inside it stay writable.
    for i in range(len(ancestors)):
        profile += f'(deny file-write* (literal (param "A{i}")))'
    # DNS is answered by a system service, so denying sockets isn't enough.
    if not network:
        profile += (
            "(deny network-outbound)"
            '(deny mach-lookup (global-name "com.apple.dnssd.service"))'
        )
    # Apple events and LaunchServices opens make another app act (send a text,
    # run a script, open a window) outside the wall.
    if not apps:
        profile += "(deny appleevent-send)(deny lsopen)"
    for i in range(len(sockets)):
        profile += (
            "(deny network-outbound "
            f'(remote unix-socket (path-literal (param "S{i}"))))'
        )
    return [*params, "-p", profile]


def linux_args(
    hidden: Sequence[Path],
    sockets: Sequence[Path],
    read_only: Sequence[Path],
    *,
    network: bool = False,
    writable: Sequence[Path] = (),
) -> list[str]:
    """Bwrap args: own pid and net space, read-only binds, hidden dirs masked.

    Args:
        hidden: Directories to mask with an empty read-only tmpfs, and files to mask
            with ``/dev/null``.
        sockets: Unix sockets to mask.
        read_only: Existing paths to bind read-only.
        network: Share the host's network and name resolvers.
        writable: Existing paths inside ``read_only`` to make writable again.

    Returns:
        The arguments following ``bwrap``.
    """
    # --unshare-pid: the shell can't signal (or see) the daemon. --die-with-
    # parent: a timeout that kills bwrap takes everything inside with it.
    args = ["--dev-bind", "/", "/", "--unshare-pid"]
    args += [] if network else ["--unshare-net"]
    args += ["--die-with-parent", "--proc", "/proc"]
    # A directory bound onto itself is a mount point, so renaming it fails
    # (EBUSY) and the walled path under it can't be swapped out. These come
    # first: a later recursive bind would cover the read-only mounts.
    for ancestor in renamable_ancestors([*read_only, *hidden]):
        args += ["--bind", str(ancestor), str(ancestor)]
    for path in read_only:
        args += ["--ro-bind", str(path), str(path)]
    for path in writable:
        args += ["--bind", str(path), str(path)]
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    # /etc/resolv.conf often points into a resolver dir, so a shell with a
    # network needs them left in place.
    resolvers = () if network else SYSTEM_RESOLVERS
    dirs = [p for p in hidden if not p.is_file()]
    dirs += [p for p in resolvers if p.is_dir()]
    # A mask over a file holds only while nothing replaces the file.
    files = [p for p in hidden if p.is_file()]
    files += [p for p in sockets if p.exists()]
    files += [p for p in resolvers if p.exists() and not p.is_dir()]
    if runtime:
        dirs += [d for d in (Path(runtime) / "systemd",) if d.is_dir()]
        files += [f for f in (Path(runtime) / "bus",) if f.exists()]
    for d in dirs:
        # Read-only, so a write fails loudly instead of landing in a scratch
        # layer that vanishes when the shell restarts.
        args += ["--tmpfs", str(d), "--remount-ro", str(d)]
    for f in files:
        args += ["--ro-bind", "/dev/null", str(f)]
    return args
