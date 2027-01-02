"""Core configuration: a small flat set of keys from config.yaml, env-overridable.

Split by concern — the schema (:mod:`chief.config.schema`), the load path
(:mod:`chief.config.load`), and the writer (:mod:`chief.config.write`) — with
the public surface re-exported here so callers keep importing from
``chief.config``.
"""

from chief.config.load import load_config, load_raw, yaml_position
from chief.config.profiles import name_problem, read_profiles
from chief.config.schema import (
    FIRST_PROFILE,
    OFF,
    AliasSpec,
    AlwaysScope,
    BackendSpec,
    ClassifierSettings,
    Config,
    ConfigError,
    ProfileSpec,
    ToolProfile,
)
from chief.config.write import (
    edit_classifiers,
    edit_model_profiles,
    edit_tool_profiles,
    merge_config,
    profile_values,
    save_default_profile,
    turn_off,
)

__all__ = [
    "FIRST_PROFILE",
    "OFF",
    "AliasSpec",
    "AlwaysScope",
    "BackendSpec",
    "ClassifierSettings",
    "Config",
    "ConfigError",
    "ProfileSpec",
    "ToolProfile",
    "edit_classifiers",
    "edit_model_profiles",
    "name_problem",
    "profile_values",
    "read_profiles",
    "edit_tool_profiles",
    "load_config",
    "load_raw",
    "yaml_position",
    "merge_config",
    "save_default_profile",
    "turn_off",
]
