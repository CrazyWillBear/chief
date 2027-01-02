"""The config load path: validate config.yaml + env into a typed Config.

One strict yaml read (duplicate keys raise), then only the keys that are
actually set go through pydantic into :class:`chief.config.schema.Config` —
so every default lives on the schema and nowhere else.
"""

import dataclasses
import logging
import math
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from chief.config import coerce
from chief.config.profiles import read_profiles
from chief.config.schema import Config, ConfigError

logger = logging.getLogger(__name__)


class _StrictLoader(yaml.SafeLoader):  # type: ignore[misc]  # yaml is untyped
    """SafeLoader that raises on duplicate mapping keys."""

    # PyYAML silently keeps the last duplicate, so a shell-appended second copy of
    # a config block parses fine and every check passes. Rejecting it makes the
    # second append fail loudly at the restart gate.


def _no_duplicates(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise ConfigError(
                f"duplicate key {key!r} in config.yaml (line "
                f"{key_node.start_mark.line + 1}) — the same block was written "
                "twice; merge the copies (use chief.config_apply, never append)"
            )
        seen.add(key)
    return dict(loader.construct_mapping(node, deep=True))


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates
)


def load_raw(path: Path = Path("config.yaml")) -> dict[str, Any]:
    """Parse config.yaml into a raw mapping.

    The single yaml read the loader and the hooks phase both go through, so a
    package's ``config_keys`` are sliced from the exact same source of truth.

    Args:
        path: The config file.

    Returns:
        The raw mapping, ``{}`` when the file is absent.

    Raises:
        ConfigError: On a duplicate top-level or nested key, or a file that is
            not a mapping.
    """
    if not path.exists():
        return {}
    raw = yaml.load(path.read_text(), Loader=_StrictLoader) or {}
    if not isinstance(raw, dict):
        # The type only: the file may hold credentials, and this text is logged.
        raise ConfigError(f"{path}: must be a mapping, got {type(raw).__name__}")
    return raw


def yaml_position(exc: Exception) -> str:
    """Say where a parse failed, as `` at line L, column C``; "" if unknown.

    Unlike the error's own text, this quotes nothing of the file.
    """
    mark = exc.problem_mark if isinstance(exc, yaml.MarkedYAMLError) else None
    return f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""


# Yaml blocks: the field ``<block>_<key>`` is read from ``<block>.<key>``; every
# other field is a top-level key of its own name.
_SECTIONS = (
    "gate",
    "budget",
    "imessage",
    "shell",
    "hooks",
    "compaction",
    "update",
    "stream",
    "typesafe",
    "subagents",
    "peers",
    "squads",
)
# Fields read from the ``models`` block, beside its roles.
_IN_MODELS = ("temperature", "default_effort")
# Top-level keys a ``CHIEF_<KEY>`` env var overrides.
_ENV_KEYS = (
    "db_path",
    "socket_path",
    "max_concurrent_sessions",
    "provider_base_url",
    "web_host",
    "web_port",
    "skills_dir",
    "agents_dir",
    "classifiers_dir",
    "packages_dir",
    "packages_repo",
)
# Secrets never come from the yaml: the env var, else ``secrets/<field>``.
_SECRET_ENV = {
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "typesafe_api_key": "TYPESAFE_API_KEY",
    "web_password": "CHIEF_WEB_PASSWORD",
}
#: Env vars that carry a core secret: the shell sandbox strips them.
SECRET_ENV_NAMES = tuple(_SECRET_ENV.values())
# Read by chief.config.profiles, which never refuses a config over them.
_PROFILE_FIELDS = ("model_profiles", "default_profile", "profile_notices")
# Keys whose acceptable shapes are a judgement call (see coerce.py), applied
# whenever the key is written — even empty — before the type check.
_JUDGED: dict[str, Callable[[Any], Any]] = {
    "default_effort": partial(coerce.effort, key="models.default_effort"),
    "imessage_owner_handles": coerce.as_handles,
    "imessage_self_handles": coerce.as_handles,
    "update_autonomy": coerce.autonomy,
    "update_source": coerce.update_source,
    "packages_repo": coerce.packages_repo,
    "classifiers": coerce.classifier_settings,
    "provider_backends": coerce.backends,
    "provider_aliases": coerce.aliases,
    "gate_always_scope": coerce.always_scope,
    "stream_channel_defaults": coerce.stream_channel_defaults,
    "tool_profiles": coerce.tool_profiles,
}
_MISSING = object()
_VALIDATOR = TypeAdapter(Config)


def load_config(path: Path = Path("config.yaml")) -> Config:
    """Load config.yaml (if present), then apply env overrides.

    A key that is absent, or written with an empty value, keeps the default
    on :class:`Config`.

    Args:
        path: The config file.

    Returns:
        The typed config.

    Raises:
        ConfigError: If a value is the wrong shape or would misfire (a negative
            or NaN ``budget.cap_usd``, ``max_concurrent_sessions`` below 1),
            ``imessage.mode`` is anything but the ignored ``dedicated``, or
            ``imessage.owner_db_path`` is set without ``imessage.self_handles``.
    """
    raw = load_raw(path)
    mode = _lookup(raw, "imessage.mode")
    if mode not in (None, "", _MISSING, "dedicated"):
        raise ConfigError(
            f"imessage.mode: {mode} is not supported — sharing the owner's account "
            "was removed; chief needs its own system account and its own Apple ID. "
            "Once it has them, delete the line (docs/OPERATIONS.md)"
        )
    values: dict[str, Any] = {
        name: os.environ.get(env, coerce.read_secret(Path("secrets") / name))
        for name, env in _SECRET_ENV.items()
    }
    for field in dataclasses.fields(Config):
        if field.name in _SECRET_ENV or field.name in _PROFILE_FIELDS:
            continue
        value = _lookup(raw, yaml_key(field.name))
        if field.name in _JUDGED and value is not _MISSING:
            values[field.name] = _JUDGED[field.name](value)
        elif value not in (None, "", _MISSING):
            values[field.name] = value
    # ``models`` holds the roles plus the non-role keys, and a partial block
    # still gets the shipped ``default`` role.
    roles = dict(coerce.mapping(raw.get("models"), "models"))
    for field_name in _IN_MODELS:
        roles.pop(field_name, None)
    # A blank role is how a role gets cleared; it reads as unset.
    roles = {name: model for name, model in roles.items() if model not in (None, "")}
    values["models"] = Config().models | roles
    try:
        config = _VALIDATOR.validate_python(values)
    except ValidationError as exc:
        # ``from None``: pydantic's own text repeats the input, and the chained
        # traceback lands in the log — a block may hold credentials.
        rejected = ", ".join(f"{_path(e)} ({e['type']})" for e in exc.errors())
        raise ConfigError(_describe(exc), rejected) from None
    coerce.http_url("provider_base_url", config.provider_base_url)
    # These pass the type check but would misfire: a NaN or negative cap reads as
    # no cap at all, and zero sessions leaves every turn waiting forever.
    if not (math.isfinite(config.budget_cap_usd) and config.budget_cap_usd >= 0):
        raise ConfigError(
            f"budget.cap_usd: got {config.budget_cap_usd!r} — use 0 for no cap, or "
            "a dollar amount such as 20"
        )
    if config.max_concurrent_sessions < 1:
        raise ConfigError(
            f"max_concurrent_sessions: got {config.max_concurrent_sessions!r} — set "
            "at least 1, e.g. 10"
        )
    if config.imessage_owner_db_path and not config.imessage_self_handles:
        # Fail closed: without self_handles, chief's own replies come back out
        # of the owner's store as ordinary inbound rows and reach the bus.
        raise ConfigError(
            "imessage.owner_db_path is set but imessage.self_handles is empty "
            "— chief would read its own replies back as input; set both or "
            "neither (docs/CONFIG.md)"
        )
    if config.compaction_keep_recent < config.compaction_keep_chat:
        # A warning, not an error: configs from before keep_chat existed set
        # keep_recent low, and must still boot.
        logger.warning(
            "compaction.keep_recent (%d) is below compaction.keep_chat (%d) — "
            "using %d; raise it or lower keep_chat (docs/CONFIG.md)",
            config.compaction_keep_recent,
            config.compaction_keep_chat,
            config.compaction_keep_chat,
        )
        config = dataclasses.replace(
            config, compaction_keep_recent=config.compaction_keep_chat
        )
    config = _with_profiles(config, raw)
    _warn_missing_paths(config)
    return config


def _with_profiles(config: Config, raw: dict[str, Any]) -> Config:
    """Add the profiles, and put the default one's values where the old keys are."""
    profiles, default, notices = read_profiles(raw, config.provider_aliases.keys())
    # Said here, as only the whole config knows what runs in their place.
    if notices and not profiles:
        limit = config.unprofiled_limit
        size = f"{limit} tokens" if type(limit) is int else f"{limit:.0%} of the window"
        notices.append(
            f"no model profile works, so chats run on {config.default_model}, "
            f"effort {config.default_effort or 'not set'}, shortened at {size}"
        )
    for notice in notices:
        logger.warning("%s", notice)
    config = dataclasses.replace(config, profile_notices=tuple(notices))
    if not profiles:
        return config
    spec = profiles[default]
    return dataclasses.replace(
        config,
        model_profiles=profiles,
        default_profile=default,
        models={**config.models, "default": spec.model},
        default_effort=spec.effort,
        compaction_limit=spec.autocompact,
        compaction_ratio=Config.compaction_ratio,
    )


def _warn_missing_paths(config: Config) -> None:
    """Warn about a configured code-dir path that is not there."""
    # Not an error: the box must still boot so it can be fixed in chat. A config
    # from the old layout names these relative, and they now miss silently.
    for field, path in (
        ("packages_dir", config.packages_dir),
        ("compaction_prompt_file", config.compaction_prompt_file),
    ):
        if not path.exists():
            logger.warning(
                "%s points at %s, which does not exist — delete the key from "
                "config.yaml to use the shipped default",
                yaml_key(field),
                path.resolve(),
            )


def yaml_key(field: str) -> str:
    """Return the dotted config.yaml key a Config field is read from."""
    if field in _IN_MODELS:
        return f"models.{field}"
    section, _, key = field.partition("_")
    return f"{section}.{key}" if section in _SECTIONS else field


def _lookup(raw: dict[str, Any], dotted: str) -> Any:
    """Read one dotted key (env first where allowed); ``_MISSING`` if unset."""
    section, _, key = dotted.rpartition(".")
    if section:
        return coerce.mapping(raw.get(section), section).get(key, _MISSING)
    if key in _ENV_KEYS:
        # ``or``: an empty env var must not hide what the yaml says.
        return os.environ.get(f"CHIEF_{key.upper()}") or raw.get(key, _MISSING)
    return raw.get(key, _MISSING)


def _describe(exc: ValidationError) -> str:
    """Name each rejected value by its yaml key path."""
    return "; ".join(f"{_path(err)}: {err['msg']}{_got(err)}" for err in exc.errors())


def _path(err: Any) -> str:
    """Write an error's location as a yaml key path."""
    return ".".join([yaml_key(str(err["loc"][0])), *map(str, err["loc"][1:])])


# Blocks where someone may have written a credential inline.
_UNQUOTED = ("mcp_servers", "models", "provider_backends", "provider_aliases")


def _got(err: Any) -> str:
    """Quote the rejected value, unless its block can hold inline credentials."""
    # An mcp server spec may carry header tokens; the message lands in the log.
    return "" if err["loc"][0] in _UNQUOTED else f", got {err['input']!r}"
