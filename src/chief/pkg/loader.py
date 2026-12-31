"""Packages: manifest + INSTALL.md/UNINSTALL.md conventions the agent follows.

A package is a directory holding a ``manifest.yaml`` (name, description,
skills, config keys, secrets), an ``INSTALL.md`` the agent walks through to
install with the file tools, and an ``UNINSTALL.md`` whose final step deletes
itself as the completion signal. Discovery is done by the ``chief-pkg`` CLI
(see ``chief.pkg.cli``); this module just parses manifests and scans the two
roots — bundled ``packages/`` and the local clone of the chief-packages repo.
"""

import importlib.util
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from chief.mcp_manifest import McpServerSpec as McpServerSpec
from chief.mcp_manifest import parse_mcp_servers, validate_mcp_servers

logger = logging.getLogger(__name__)

CLONED_PACKAGES_DIR = Path("data/packages")
_UNSAFE_NAME_CHAR = re.compile(r"[^a-zA-Z0-9._-]")


def sanitize_package_name(name: str) -> str:
    """Reduce a package name to the slug charset ``[a-zA-Z0-9._-]``.

    A crafted name can then neither break a quoted attribute nor carry a path
    separator.

    Args:
        name: The package name.

    Returns:
        ``name`` with every other character dropped.
    """
    return _UNSAFE_NAME_CHAR.sub("", name)


def is_safe_package_name(name: str) -> bool:
    """Check that a package name is already a clean, non-traversal slug.

    Args:
        name: The package name.

    Returns:
        True when ``name`` is non-empty, unchanged by sanitizing, and not
        ``.`` or ``..``.
    """
    return (
        bool(name) and name == sanitize_package_name(name) and name not in (".", "..")
    )


def dep_importable(dep: str) -> bool:
    """Check whether one manifest ``python_deps`` entry imports.

    Args:
        dep: An import name such as ``yaml``, never a distribution name.

    Returns:
        ``True`` if the module can be found.
    """
    try:
        return importlib.util.find_spec(dep) is not None
    except ModuleNotFoundError:
        # A dotted name whose parent package is absent makes ``find_spec`` raise
        # instead of returning None: same answer, not there.
        return False


def config_value(
    config_raw: Mapping[str, object], key: str, default: object = None
) -> object:
    """Read a dotted manifest key from the raw config.

    Args:
        config_raw: The raw, nested ``config.yaml`` contents.
        key: A dotted key such as ``imessage.enabled``.
        default: Returned when the key is absent.

    Returns:
        The value at ``key``, or ``default``.
    """
    # Manifests name keys the way ``config_apply`` takes them, but the raw config is
    # nested, so a flat lookup would miss every nested key. A non-mapping partway
    # down is a misconfiguration, read as absent rather than raised.
    node: object = config_raw
    for part in key.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    return node


@dataclass(frozen=True)
class HookSpec:
    """Where a package's agent-loop hooks live.

    Attributes:
        module: The module file, relative to the package dir.
        register: The ``register(context, hooks)`` entry point in that module.
    """

    module: str
    register: str


@dataclass(frozen=True)
class Package:
    """One package as declared by its manifest, plus where it was found.

    Attributes:
        path: The package directory.
        skills: Package-relative skill paths the install copies.
        config_keys: Dotted config keys the package needs.
        private_folder_keys: Dotted config keys whose values are private folders
            (a string or a list of them), hidden from the sandboxed shell and
            the file tools of a chat with other people.
        secrets: Secret file names the package needs.
        python_deps: Import names the package needs importable.
        hooks: Where its agent-loop hooks live, if it has any.
        mcp_servers: MCP servers the package declares.
    """

    name: str
    description: str
    path: Path
    skills: tuple[str, ...] = ()
    config_keys: tuple[str, ...] = ()
    private_folder_keys: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    python_deps: tuple[str, ...] = ()
    hooks: HookSpec | None = None
    mcp_servers: tuple[McpServerSpec, ...] = ()

    def install_md(self) -> str:
        """Read the package's ``INSTALL.md``.

        Returns:
            Its text, or an empty string when there is none.
        """
        install = self.path / "INSTALL.md"
        return install.read_text() if install.exists() else ""


class PackageLibrary:
    """Scans the package roots; first root wins on a name collision."""

    def __init__(self, roots: tuple[Path, ...]) -> None:
        """Set the roots to scan.

        Args:
            roots: Directories of packages, highest priority first.
        """
        self._roots = roots

    def scan(self) -> list[Package]:
        """Parse every package manifest under the roots.

        Returns:
            One package per name; unparseable manifests are skipped.
        """
        packages: dict[str, Package] = {}
        for root in self._roots:
            for manifest in sorted(root.glob("*/manifest.yaml")):
                package = _parse(manifest)
                # First root wins on a name collision (bundled beats cloned).
                if package is not None and package.name not in packages:
                    packages[package.name] = package
        return list(packages.values())

    def get(self, name: str) -> Package | None:
        """Find a package by name.

        Args:
            name: The package name.

        Returns:
            The package, or ``None`` if no root has it.
        """
        return next((p for p in self.scan() if p.name == name), None)


def validate(roots: tuple[Path, ...]) -> list[str]:
    """Check the well-formedness of every manifest under the roots.

    Args:
        roots: Directories of packages.

    Returns:
        One message per problem; empty means each ``manifest.yaml`` parses to a
        mapping with a non-empty name and description.
    """
    # Runs in the done-check so a broken manifest fails it rather than shipping.
    problems: list[str] = []
    for root in roots:
        for manifest in sorted(root.glob("*/manifest.yaml")):
            problems.extend(_validate_manifest(manifest))
    return problems


def _validate_manifest(manifest: Path) -> list[str]:
    try:
        meta = yaml.safe_load(manifest.read_text())
    except yaml.YAMLError as exc:
        return [f"{manifest}: not valid yaml ({exc})"]
    if not isinstance(meta, dict):
        return [f"{manifest}: not a mapping"]
    problems = []
    if not str(meta.get("name") or "").strip():
        problems.append(f"{manifest}: missing 'name'")
    if not str(meta.get("description") or "").strip():
        problems.append(f"{manifest}: missing 'description'")
    problems.extend(_validate_hooks(manifest, meta.get("hooks")))
    problems.extend(validate_mcp_servers(manifest, meta.get("mcp_servers")))
    return problems


def _validate_hooks(manifest: Path, hooks: object) -> list[str]:
    """Report a declared ``hooks`` block that lacks ``module`` or ``register``."""
    if hooks is None:
        return []
    if (
        not isinstance(hooks, dict)
        or not str(hooks.get("module") or "").strip()
        or not str(hooks.get("register") or "").strip()
    ):
        return [f"{manifest}: 'hooks' must set non-empty 'module' and 'register'"]
    return []


def parse_manifest(text: str, manifest: Path) -> Package | None:
    """Parse a manifest that may come from anywhere; never raises.

    Args:
        text: The manifest's contents.
        manifest: The file it is, or will be.

    Returns:
        The package, or ``None``, logged, when it is not a valid manifest.
    """
    try:
        return _build(yaml.safe_load(text) or {}, manifest)
    except Exception as exc:
        # PyYAML raises nearly anything on a bad value (a date like 2026-13-45), and
        # the clone updates unattended: one manifest must never stop a boot.
        logger.warning("package manifest %s is not valid; skipping: %s", manifest, exc)
        return None


def _parse(manifest: Path) -> Package | None:
    try:
        text = manifest.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("package manifest %s can't be read; skipping: %s", manifest, exc)
        return None
    return parse_manifest(text, manifest)


def _build(meta: object, manifest: Path) -> Package:
    if not isinstance(meta, dict):
        raise TypeError("it is not a yaml mapping")
    return Package(
        name=str(meta.get("name") or manifest.parent.name),
        description=str(meta.get("description") or "").strip(),
        path=manifest.parent,
        skills=_names(meta, "skills"),
        config_keys=_names(meta, "config_keys"),
        private_folder_keys=_names(meta, "private_folder_keys"),
        secrets=_names(meta, "secrets"),
        python_deps=_names(meta, "python_deps"),
        hooks=_parse_hooks(meta.get("hooks")),
        mcp_servers=parse_mcp_servers(meta.get("mcp_servers")),
    )


def _names(meta: dict[object, object], key: str) -> tuple[str, ...]:
    listed = meta.get(key) or []
    if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
        raise TypeError(f"{key} is not a list of names")
    return tuple(listed)


def _parse_hooks(hooks: object) -> HookSpec | None:
    """Build a HookSpec from a well-formed mapping, else ``None``."""
    # Silent on a malformed block: ``validate`` reports it loudly instead.
    if isinstance(hooks, dict) and hooks.get("module") and hooks.get("register"):
        return HookSpec(module=str(hooks["module"]), register=str(hooks["register"]))
    return None
