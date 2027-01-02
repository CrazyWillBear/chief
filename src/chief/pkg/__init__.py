"""Package management: the loader/library, the discovery CLI, the clone sync.

The library surface is re-exported here so callers import from `chief.pkg`
rather than reaching into `chief.pkg.loader`.
"""

from chief.pkg.loader import (
    CLONED_PACKAGES_DIR,
    HookSpec,
    McpServerSpec,
    Package,
    PackageLibrary,
    config_value,
    dep_importable,
    hook_problems,
    is_safe_package_name,
    sanitize_package_name,
    validate,
)

__all__ = [
    "CLONED_PACKAGES_DIR",
    "HookSpec",
    "McpServerSpec",
    "Package",
    "PackageLibrary",
    "config_value",
    "dep_importable",
    "hook_problems",
    "is_safe_package_name",
    "sanitize_package_name",
    "validate",
]
