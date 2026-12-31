"""Core configuration: a small flat set of keys from config.yaml, env-overridable.

Split by concern — the schema (:mod:`chief.config.schema`), the load path
(:mod:`chief.config.load`), and the writer (:mod:`chief.config.write`) — with
the public surface re-exported here so callers keep importing from
``chief.config``.
"""

from chief.config.load import load_config, load_raw, yaml_position
from chief.config.schema import (
    OFF,
    AliasSpec,
    AlwaysScope,
    BackendSpec,
    ClassifierSettings,
    Config,
    ConfigError,
    ToolProfile,
)
from chief.config.write import (
    edit_classifiers,
    edit_tool_profiles,
    merge_config,
    turn_off,
)

__all__ = [
    "OFF",
    "AliasSpec",
    "AlwaysScope",
    "BackendSpec",
    "ClassifierSettings",
    "Config",
    "ConfigError",
    "ToolProfile",
    "edit_classifiers",
    "edit_tool_profiles",
    "load_config",
    "load_raw",
    "yaml_position",
    "merge_config",
    "turn_off",
]
