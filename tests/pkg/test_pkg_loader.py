"""Package conventions: manifest parsing and two-root scan (bundled wins)."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from chief.config import load_config
from chief.mcpclient.config import start_dir
from chief.pkg import HookSpec, McpServerSpec, PackageLibrary, config_value, validate
from chief.pkg.cli import verify_install

REPO_PACKAGES = Path(__file__).parent.parent.parent / "packages"


def write_package(root: Path, name: str, description: str = "") -> None:
    pkg = root / name
    pkg.mkdir(parents=True)
    (pkg / "manifest.yaml").write_text(f"name: {name}\ndescription: {description}\n")
    (pkg / "INSTALL.md").write_text(f"# Installing {name}\n")


def test_scan_merges_roots_and_bundled_wins_collisions(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    cloned = tmp_path / "cloned"
    write_package(bundled, "alpha", "bundled alpha")
    write_package(cloned, "alpha", "cloned alpha")
    write_package(cloned, "beta", "cloned beta")
    library = PackageLibrary((bundled, cloned))
    packages = {p.name: p for p in library.scan()}
    assert set(packages) == {"alpha", "beta"}
    assert packages["alpha"].description == "bundled alpha"
    assert (packages["beta"].hooks, packages["beta"].mcp_servers) == (None, ())
    assert library.get("beta") == packages["beta"]
    assert library.get("ghost") is None


def test_bundled_packages_carry_skill_and_install_md() -> None:
    library = PackageLibrary((REPO_PACKAGES,))
    for name in ("screening", "build-imessage"):
        package = library.get(name)
        assert package is not None, name
        assert f"skills/{name}" in package.skills
        assert package.install_md().strip()


def test_obsidian_memory_manifest_is_well_formed() -> None:
    # The first code-shipping hook package must validate with a well-formed
    # hooks block and its single top-level config key.
    assert validate((REPO_PACKAGES,)) == []
    package = PackageLibrary((REPO_PACKAGES,)).get("obsidian-memory")
    assert package is not None
    assert package.hooks == HookSpec(module="hooks.py", register="register")
    assert package.config_keys == ("obsidian_memory",)
    assert package.private_folder_keys == ("obsidian_memory.vault_paths",)
    assert "skills/obsidian-memory" in package.skills
    assert package.install_md().strip()


def test_config_value_walks_dotted_keys_and_falls_back_to_default() -> None:
    raw = {"obsidian_memory": {"vault_paths": ["a"]}, "flat": "on"}
    assert config_value(raw, "obsidian_memory.vault_paths") == ["a"]
    assert config_value(raw, "obsidian_memory.missing") is None
    assert config_value(raw, "obsidian_memory.missing", "dflt") == "dflt"
    # A scalar partway down is misconfiguration: absent, not an error.
    assert config_value(raw, "flat.deeper", "dflt") == "dflt"


def test_manifest_mcp_servers_block_parses_to_specs(tmp_path: Path) -> None:
    pkg = tmp_path / "withmcp"
    pkg.mkdir()
    (pkg / "manifest.yaml").write_text(
        "name: withmcp\ndescription: d\n"
        "mcp_servers:\n"
        "  fetch:\n"
        "    command: [npx, fetch-mcp]\n"
        "    color: purple\n"  # unrecognized key — dropped silently, not raised
        "  remote:\n"
        "    url: https://example.com/mcp\n"
    )
    package = PackageLibrary((tmp_path,)).get("withmcp")
    assert package is not None
    assert set(package.mcp_servers) == {
        McpServerSpec(name="fetch", command=("npx", "fetch-mcp")),
        McpServerSpec(name="remote", url="https://example.com/mcp"),
    }


@pytest.mark.parametrize(
    ("block", "problem"),
    [
        ("[not, a, mapping]", "mcp_servers' must be a mapping"),
        ("{x: {color: red}}", "exactly one of"),
        ("{x: {url: https://x, command: [x]}}", "exactly one of"),
        # Read as a list, a bare string would become one argument per letter.
        ("{x: {command: npx}}", "mcp_servers.x.command"),
        ("{x: {command: 5}}", "mcp_servers.x.command"),
        ("{x: {command: [1, 2]}}", "mcp_servers.x.command"),
        ("{x: {url: [not, a, url]}}", "mcp_servers.x.url"),
    ],
)
def test_a_bad_mcp_block_is_reported_and_never_breaks_the_scan(
    tmp_path: Path, block: str, problem: str
) -> None:
    write_package(tmp_path, "bad", f"d\nmcp_servers: {block}")
    write_package(tmp_path, "good", "d")
    (found,) = validate((tmp_path,))
    assert problem in found
    # A cloned package is never validated, so the scan meets the same block.
    packages = {p.name: p for p in PackageLibrary((tmp_path,)).scan()}
    assert set(packages) == {"bad", "good"}
    # Only the server that names both transports is readable enough to keep.
    kept = [server.command for server in packages["bad"].mcp_servers]
    assert kept == ([("x",)] if "https://x" in block else [])


def test_only_obsidian_memory_of_the_bundled_packages_has_mcp_servers() -> None:
    # The others declare `mcp_servers: {}` (issue #238), which must still validate
    # clean and parse to an empty tuple.
    assert validate((REPO_PACKAGES,)) == []
    for package in PackageLibrary((REPO_PACKAGES,)).scan():
        names = {server.name for server in package.mcp_servers}
        ours = package.name == "obsidian-memory"
        assert names == ({"chatnotes", "vault"} if ours else set()), package.name


@pytest.mark.parametrize(
    ("module", "body", "problem"),
    [
        ("typo.py", "def register(c, h): ...", "no Python file"),
        ("hooks", "def register(c, h): ...", "no Python file"),
        ("hooks.py", "def regster(c, h): ...", "no 'register'"),
        ("hooks.py", "class Box:\n    def register(self): ...", "no 'register'"),
        ("hooks.py", "def register(:", "can't be read"),
        ("hooks.py", "async def register(c, h): ...", None),
        ("hooks.py", "from elsewhere import setup as register", None),
        ("hooks.py", "from elsewhere import *", None),
        ("hooks.py", "try:\n    import register\nexcept ImportError: ...", None),
        ("hooks.py", "register = build()", None),
    ],
)
def test_a_hook_module_or_function_that_is_not_there_is_reported(
    tmp_path: Path, module: str, body: str, problem: str | None
) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "manifest.yaml").write_text(
        f"name: pkg\ndescription: d\nhooks:\n  module: {module}\n  register: register\n"
    )
    (pkg / "hooks.py").write_text(body)
    (pkg / "hooks").write_text(body)
    found = validate((tmp_path,))
    assert (found == []) if problem is None else (problem in found[0])
    # ``chief-pkg verify`` says the same, before the next start skips the package.
    [package] = PackageLibrary((tmp_path,)).scan()
    said = verify_install(package, {"pkg": {}}, {}, envs_root=tmp_path / "envs")
    assert [line for line in found if line.endswith(tuple(said))] == found
    assert len(said) == len(found)


def test_only_a_package_that_needs_a_restart_asks_for_one() -> None:
    # A restart cuts off subagents and open approval cards; a skill goes live alone.
    for package in PackageLibrary((REPO_PACKAGES,)).scan():
        needed = bool(package.hooks or package.mcp_servers or package.config_keys)
        for guide in ("INSTALL.md", "UNINSTALL.md"):
            asks = "`restart`" in (REPO_PACKAGES / package.name / guide).read_text()
            assert asks == needed, f"{package.name}/{guide}"


def test_a_bundled_uninstall_ends_by_deregistering_and_deletes_no_tracked_file() -> (
    None
):
    # The package folder is part of chief's checkout: the registry is the marker.
    for package in PackageLibrary((REPO_PACKAGES,)).scan():
        guide = (package.path / "UNINSTALL.md").read_text()
        assert "Delete this `UNINSTALL.md`" not in guide, package.name
        steps = re.split(r"^\d+\. ", guide, flags=re.M)[1:]
        marked = [
            at
            for at, step in enumerate(steps)
            if f"chief.registry_apply {package.name} --remove" in " ".join(step.split())
        ]
        after = steps[marked[0] + 1 :] if marked else steps
        assert marked and all("restart" in step for step in after), package.name


# --- installer static checks ------------------------------------------------
#
# Package installers are the one executable surface the done-check never runs:
# they are shell and they mutate the instance. A broken
# one stays silent until an owner installs. Both checks below are cheap and
# catch the two failure modes that actually shipped (see git log for the
# obsidian-memory installer chief once edited into an unrunnable state).

# ${x:-}, ${x:?}, ${x:+} supply or demand a value, so an unassigned name there
# is deliberate — that is how an installer declares an env parameter.
_GUARDED = re.compile(r"\$\{(\w+)\s*:[-?+]")
_USED = re.compile(r"\$\{(\w+)[}\s:]|\$(\w+)")
# A bare NAME= anywhere, so `if ! served=$(...)` and `x=1; y=2` both count.
# Deliberately lax: over-counting an assignment only makes this check quieter,
# while under-counting would cry wolf on every installer.
_ASSIGNED = re.compile(r"(?<![\w$-])(\w+)=(?!=)")
_FOR = re.compile(r"^\s*for\s+(\w+)\s+in\b", re.M)
# `read -r a b c` binds every trailing name, not just the first.
_READ = re.compile(r"\bread\s+((?:-\w+\s+)*)([\w\s]+)")
# Set by the shell itself, never assigned by the script.
_SHELL_PROVIDED = {
    "0",
    "BASH_SOURCE",
    "HOME",
    "IFS",
    "PATH",
    "PWD",
    "USER",
    "UID",
    "OSTYPE",
    "RANDOM",
    "LINENO",
    "FUNCNAME",
    "SHELL",
    "TMPDIR",
    "HOSTNAME",
    "PS1",
}


def _installers() -> list[Path]:
    found = sorted(REPO_PACKAGES.glob("*/install.sh"))
    assert found, "no package installers found — glob or layout changed"
    return found


def unguarded_undefined_vars(script: str) -> set[str]:
    """Names expanded bare (no ``:-``/``:?``/``:+``) and never assigned.

    This is the shape that broke the obsidian-memory installer: an edit
    deleted the loop building ``writable_yaml`` while leaving ``$writable_yaml``
    in the config_apply call below it. Under ``set -u`` that aborts the install.
    ``bash -n`` cannot see it — the syntax is perfectly valid.
    """
    guarded = set(_GUARDED.findall(script))
    assigned = set(_ASSIGNED.findall(script)) | set(_FOR.findall(script))
    for _flags, names in _READ.findall(script):
        assigned |= set(names.split())
    used = {a or b for a, b in _USED.findall(script)}
    return used - guarded - assigned - _SHELL_PROVIDED - {""}


def test_every_package_installer_is_syntactically_valid() -> None:
    broken = []
    for path in _installers():
        result = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True
        )
        if result.returncode != 0:
            broken.append(f"{path.parent.name}: {result.stderr.strip()}")
    assert not broken, "installers with shell syntax errors:\n" + "\n".join(broken)


def test_every_package_installer_defines_the_vars_it_expands() -> None:
    offenders = []
    for path in _installers():
        missing = unguarded_undefined_vars(path.read_text())
        if missing:
            offenders.append(f"{path.parent.name}: {sorted(missing)}")
    assert not offenders, (
        "installers expanding names they never assign and do not guard with "
        "${x:-}/${x:?} — fatal under `set -u`:\n" + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "name", sorted(p.parent.name for p in REPO_PACKAGES.glob("*/install.sh"))
)
def test_a_package_installer_runs_from_the_instance(name: str, tmp_path: Path) -> None:
    """The shell's cwd is the instance, not the checkout holding the sources."""
    instance, bin_dir = tmp_path / "instance", tmp_path / "bin"
    instance.mkdir()
    bin_dir.mkdir()
    uv_log = tmp_path / "uv-project.log"
    for tool in ("uv", "imsg", "brew"):
        stub = bin_dir / tool
        log = f'echo "$UV_PROJECT" >>"{uv_log}"\n' if tool == "uv" else ""
        stub.write_text(f"#!/bin/sh\n{log}exit 0\n")
        stub.chmod(0o755)

    result = subprocess.run(
        ["bash", str(REPO_PACKAGES / name / "install.sh")],
        cwd=instance,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "IMESSAGE_HANDLES": "+15551234567",
            "VAULT_PATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert any(instance.rglob("*.*")), "nothing was installed"
    projects = uv_log.read_text().splitlines()
    assert all(projects), "an installer ran uv without naming chief's project"
    assert {Path(p).resolve() for p in projects} == {REPO_PACKAGES.parent}


def test_the_memory_installer_adds_its_servers_and_keeps_the_owners_approvals(
    tmp_path: Path,
) -> None:
    instance, bin_dir = tmp_path / "instance", tmp_path / "bin"
    instance.mkdir()
    bin_dir.mkdir()
    # `uv run python ...` runs the Python these tests run on.
    stub = bin_dir / "uv"
    stub.write_text(f'#!/bin/sh\nshift 2\nexec "{sys.executable}" "$@"\n')
    stub.chmod(0o755)
    config = instance / "config.yaml"
    config.write_text("# mine\ngate:\n  approved: [web_fetch]\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CHIEF_HOME": str(instance),
        "VAULT_PATH": str(tmp_path),
    }
    command = ["bash", str(REPO_PACKAGES / "obsidian-memory/install.sh")]
    for _again in range(2):
        subprocess.run(command, cwd=instance, env=env, check=True)

    raw = yaml.safe_load(config.read_text())
    assert "# mine" in config.read_text()
    # Search is not approved for every chat: the package's hook clears the owner's.
    tools = ["web_fetch", "mcp_chatnotes_write"]
    assert raw["gate"]["approved"] == tools
    servers = raw["mcp_servers"]
    assert servers["chatnotes"]["opt_in"] is True
    for name, verb in (("chatnotes", "serve-chat-notes"), ("vault", "serve-vault")):
        assert servers[name]["session_context"] is True
        # Where config.yaml and the index are: chief's default is its code folder.
        entry = servers[name]
        started = start_dir(entry["command"], entry.get("cwd"), instance)
        assert started == instance
        program, argument = servers[name]["command"]
        assert argument == verb
        assert Path(program) == REPO_PACKAGES.parent / ".venv/bin/chief-memory"
    assert load_config(config).gate_approved == tuple(tools)


def test_the_check_catches_the_bug_that_shipped() -> None:
    """Guard the guard, using the real regression.

    Reduced from an installer the agent once edited: the writable_yaml builder
    is gone, its use is not.
    """
    broken = (
        "set -euo pipefail\n"
        'WRITABLE_PATHS="${WRITABLE_PATHS:-}"\n'
        ': "${VAULT_PATH:?set VAULT_PATH}"\n'
        "uv run python -m chief.config_apply "
        '"obsidian_memory.writable_paths=$writable_yaml"\n'
    )
    assert unguarded_undefined_vars(broken) == {"writable_yaml"}
    # The env parameters it *does* guard are not flagged.
    assert "VAULT_PATH" not in unguarded_undefined_vars(broken)
    assert "WRITABLE_PATHS" not in unguarded_undefined_vars(broken)


def test_scan_skips_a_manifest_that_is_not_a_mapping(tmp_path: Path) -> None:
    for name, body in (("listy", "- a\n- b\n"), ("stringy", "just text\n")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "manifest.yaml").write_text(body)
    good = tmp_path / "good"
    good.mkdir()
    (good / "manifest.yaml").write_text("name: good\ndescription: fine\n")
    assert [p.name for p in PackageLibrary((tmp_path,)).scan()] == ["good"]
