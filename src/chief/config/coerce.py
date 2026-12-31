"""Per-value coercion for the config load path.

Split out of ``load.py`` so that file stays the field table and this one holds
the "what shapes are acceptable, and what is a foot-gun worth refusing at
boot" judgements. Everything here raises :class:`ConfigError` rather than
coercing a value whose wrong reading would fail silently later.

``list_problem`` is also the check ``chief.subagents.tool_filter`` runs on an
agent file's or a spawn's lists, so the two refuse the same things.
"""

import fnmatch
import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from chief.config.schema import (
    DEFAULT_PACKAGES_REPO,
    DEFAULT_UPDATE_SOURCE,
    FULL,
    OFF,
    TEXTING,
    AlwaysScope,
    BackendSpec,
    ClassifierSettings,
    ConfigError,
    ToolProfile,
)
from chief.permissions import read_permissions
from chief.policy import DEFAULT_CHANNEL_DEFAULTS, StreamPolicy

logger = logging.getLogger(__name__)

AUTONOMY_VALUES = ("off", "clean-only", "full")
# Backend keys from before sampling moved onto each alias.
_LEGACY_BACKEND_KEYS = ("send_temperature", "reasoning_effort")
# An allowlist: git runs a command for ``ext::`` and reads a leading ``-`` as
# an option.
_SOURCE_PREFIXES = ("https://", "ssh://", "git@", "file://", "/")
#: The built-in profile computed from the tool specs.
READONLY = "readonly"
#: A detached subagent's only line to its parent, so no list may deny it.
PARENT_TOOL = "send_msg"
# Chief's own web login secrets, which are not model keys.
_WEB_SECRETS = (Path("secrets/web_password"), Path("secrets/web_session_secret"))


def read_secret(path: Path) -> str:
    """Read a secret file.

    Args:
        path: The secret file.

    Returns:
        Its stripped contents, or ``""`` when the file is absent or this process
        may not read it — a chief command run from the sandboxed shell sees
        ``secrets/`` but cannot read it, and must still load its config.
    """
    try:
        return path.read_text().strip() if path.exists() else ""
    except PermissionError:
        return ""


def mapping(value: Any, key: str) -> dict[str, Any]:
    """Read a yaml block, taking an empty one as ``{}``.

    Args:
        value: The raw config value.
        key: The config key, named in the error.

    Returns:
        The mapping.

    Raises:
        ConfigError: If ``value`` is set but is not a mapping.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        # The type only: a block may hold credentials, and this text is logged.
        raise ConfigError(f"{key} must be a mapping, got {type(value).__name__}")
    return value


def as_handles(value: Any) -> tuple[str, ...]:
    """Coerce ``imessage.owner_handles`` into a tuple of strings.

    A single quoted string becomes a one-element tuple; a list/tuple becomes
    per-element strings; missing/empty becomes ``()``.

    Args:
        value: The raw config value.

    Returns:
        The handles as strings.

    Raises:
        ConfigError: If ``value`` is a bare numeric scalar or a mapping.
    """
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list | tuple) and all(isinstance(v, str) for v in value):
        return tuple(value)
    # A bare ``+15551234567`` parses as the int 15551234567, silently dropping the
    # "+"; coercing it would scope to the wrong chat and fail silently. Raising
    # also turns a ``tuple(int)`` TypeError deep in boot (a boot loop) into an
    # actionable error.
    raise ConfigError(
        f"imessage.owner_handles: got {value!r} — quote each handle so YAML keeps "
        "the leading '+', e.g. ['+15551234567']"
    )


def autonomy(value: Any) -> str:
    """Coerce ``update.autonomy``; reject anything outside the three values.

    Args:
        value: The raw config value.

    Returns:
        One of ``off``, ``clean-only`` or ``full``.

    Raises:
        ConfigError: If ``value`` is not one of those levels.
    """
    # A typo must not read as permission, nor as a silent ``off``: an unknown
    # value would decide unattended conflict resolution by accident, so it fails
    # the restart gate instead.
    if isinstance(value, bool):
        # YAML reads a bare ``off`` as False, which is what the owner meant.
        # A bare ``on``/``true`` names no level and is refused, not guessed at.
        if not value:
            return "off"
        raise ConfigError(
            "update.autonomy must be off, clean-only, or full — YAML read a "
            "bare on/true, which names no level; quote the value you meant."
        )
    parsed = str(value).strip()
    if parsed not in AUTONOMY_VALUES:
        raise ConfigError(
            f"update.autonomy must be {', '.join(AUTONOMY_VALUES)} — got {parsed!r}"
        )
    return parsed


def update_source(value: Any) -> str:
    """Coerce ``update.source``; accept only a repo URL or an absolute path.

    Args:
        value: The raw config value.

    Returns:
        The source, or the official repo when unset.

    Raises:
        ConfigError: If ``value`` is not an accepted repo location.
    """
    if value is None or value == "":
        return DEFAULT_UPDATE_SOURCE
    return _git_source("update.source", value)


def packages_repo(value: Any) -> str:
    """Coerce ``packages_repo``; accept what ``update.source`` does, or nothing.

    Args:
        value: The raw config value.

    Returns:
        The repo; the official one when left blank, or ``""`` when set to that: then
        no packages are fetched.

    Raises:
        ConfigError: If ``value`` is not an accepted repo location.
    """
    if value is None:
        return DEFAULT_PACKAGES_REPO
    return "" if value == "" else _git_source("packages_repo", value)


def _git_source(key: str, value: Any) -> str:
    if isinstance(value, str) and value.strip().startswith(_SOURCE_PREFIXES):
        return value.strip()
    raise ConfigError(
        f"{key} must start with {', '.join(_SOURCE_PREFIXES)} — got {value!r}"
    )


# Backend wire kinds and the base_url each defaults to (None = required).
BACKEND_KINDS = {"openai": None, "anthropic": "https://api.anthropic.com/v1"}


def backends(raw: Any) -> dict[str, BackendSpec]:
    """Coerce ``provider_backends`` into typed backend specs.

    Args:
        raw: The raw ``provider_backends`` mapping.

    Returns:
        The specs by backend name.

    Raises:
        ConfigError: If a backend is not a mapping, or has an unknown kind
            or no base URL.
    """
    out: dict[str, BackendSpec] = {}
    legacy: list[str] = []
    for name, raw_spec in mapping(raw, "provider_backends").items():
        spec = mapping(raw_spec, f"provider_backends.{name}")
        legacy += [f"{name}.{key}" for key in _LEGACY_BACKEND_KEYS if key in spec]
        kind = str(spec.get("kind", "openai"))
        if kind not in BACKEND_KINDS:
            raise ConfigError(
                f"provider_backends.{name}.kind must be one of "
                f"{', '.join(BACKEND_KINDS)} — got {kind!r}"
            )
        base_url = spec.get("base_url") or BACKEND_KINDS[kind]
        if not base_url:
            raise ConfigError(f"provider_backends.{name} needs a base_url")
        url = http_url(f"provider_backends.{name}.base_url", base_url)
        key, source = _backend_key(name, spec)
        out[name] = BackendSpec(base_url=url, api_key=key, kind=kind, key_source=source)
    if legacy:
        logger.warning(
            "provider_backends: %s no longer do anything — set effort / "
            "temperature on each model's alias instead (docs/CONFIG.md)",
            ", ".join(legacy),
        )
    return out


def http_url(key: str, value: Any) -> str:
    """Accept an address only with ``http`` or ``https`` and a host.

    Args:
        key: The config key, named in the error.
        value: The raw config value.

    Returns:
        The address.

    Raises:
        ConfigError: If it is no such address.
    """
    try:
        parts = urlsplit(str(value))
        usable = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        usable = False
    if not usable:
        # Not quoted: an address may hold a credential.
        raise ConfigError(f"{key} must be an http(s) address with a host")
    return str(value)


def aliases(raw: Any) -> dict[str, dict[str, Any]]:
    """Coerce ``provider_aliases``, reading an alias's YAML ``off`` effort as off.

    Args:
        raw: The raw ``provider_aliases`` mapping.

    Returns:
        Each alias's mapping with ``effort`` normalized; its shape is left to
        the schema (``temperature: off`` is already a bool there).

    Raises:
        ConfigError: If an alias is not a mapping, or its effort is a bare
            on/true, which names no level.
    """
    out: dict[str, dict[str, Any]] = {}
    for name, raw_spec in mapping(raw, "provider_aliases").items():
        spec = dict(mapping(raw_spec, f"provider_aliases.{name}"))
        if "effort" in spec:
            spec["effort"] = effort(spec["effort"], f"provider_aliases.{name}.effort")
        out[name] = spec
    return out


def effort(raw: Any, key: str) -> Any:
    """Coerce an effort level, reading YAML's ``off`` as off and blank as unset.

    Args:
        raw: The raw value.
        key: The yaml key it was read from.

    Returns:
        The level, :data:`OFF` or None; any other shape is left to the schema.

    Raises:
        ConfigError: If it is a bare on/true, which names no level.
    """
    # YAML reads a bare ``off``/``no`` as False, which is what the owner meant.
    if raw is False or (isinstance(raw, str) and raw.lower() == OFF):
        return OFF
    if raw is True:
        raise ConfigError(
            f"{key}: YAML read a bare on/true, which names no level — quote the "
            "level you meant, or write off"
        )
    return None if raw == "" else raw


def classifier_settings(raw: Any) -> dict[str, ClassifierSettings]:
    """Coerce ``classifiers``: each classifier's own model and scores.

    Args:
        raw: The raw ``classifiers`` mapping, ``<name>: {model, threshold,
            thresholds}``.

    Returns:
        The settings by classifier name; an entry with nothing set is left out.

    Raises:
        ConfigError: If an entry is not a mapping, holds a key other than
            ``model``, ``threshold`` or ``thresholds``, its model is not text, or
            a score is not a number from above 0 to 1.
    """
    out: dict[str, ClassifierSettings] = {}
    for name, raw_spec in mapping(raw, "classifiers").items():
        key = f"classifiers.{name}"
        spec = mapping(raw_spec, key)
        # A typo here would quietly leave another model or score in force.
        if unknown := sorted(str(k) for k in spec if k not in _CLASSIFIER_KEYS):
            raise ConfigError(
                f"{key}: unknown key {', '.join(unknown)} — only model, threshold "
                "and thresholds can be set"
            )
        model = spec.get("model")
        if model not in (None, "") and not isinstance(model, str):
            # The type only: a mapping here may hold a credential.
            kind = type(model).__name__
            raise ConfigError(f"{key}.model: must be a model name, got {kind}")
        threshold = spec.get("threshold")
        scores = mapping(spec.get("thresholds"), f"{key}.thresholds")
        thresholds = {
            str(check): _score(score, f"{key}.thresholds.{check}")
            for check, score in scores.items()
        }
        if model in (None, "") and threshold is None and not thresholds:
            continue
        out[str(name)] = ClassifierSettings(
            model or None,
            None if threshold is None else _score(threshold, f"{key}.threshold"),
            thresholds,
        )
    return out


_CLASSIFIER_KEYS = ("model", "threshold", "thresholds")


def _score(value: Any, key: str) -> float:
    """A 0-1 score above zero."""
    # A bool is an int to Python, and a string is no score at all. It is not
    # quoted: it may be a credential pasted in the wrong place.
    if isinstance(value, bool) or not isinstance(value, int | float):
        kind = type(value).__name__
        raise ConfigError(f"{key}: must be a number from above 0 to 1, got {kind}")
    if not 0 < value <= 1:
        raise ConfigError(f"{key}: must be a number from above 0 to 1, got {value!r}")
    return float(value)


def _backend_key(name: str, spec: dict[str, Any]) -> tuple[str, str]:
    """Resolve a backend's key, ``api_key_env`` first, and say where it is from."""
    env, secret = spec.get("api_key_env"), spec.get("api_key_secret")
    file = Path("secrets") / str(secret or "")
    # Neither error quotes what was written: it may be a pasted key.
    if str(env or "").casefold() == "chief_web_password":
        raise ConfigError(
            f"provider_backends.{name}.api_key_env: that is chief's web password, not "
            "a model key; write the name of the env var holding the model's key"
        )
    if secret and any(_same_path(file, own) for own in _WEB_SECRETS):
        raise ConfigError(
            f"provider_backends.{name}.api_key_secret: that is chief's web login "
            "secret, not a model key; write the name of the model key's file in "
            "secrets/"
        )
    if env and os.environ.get(env):
        return os.environ[env], f"env var {env}"
    if secret and (key := read_secret(file)):
        return key, str(file)
    return "", ""


def _same_path(a: Path, b: Path) -> bool:
    """Whether two paths lead to one file, there or not."""
    # Either case: a Mac's disk takes both.
    return str(a.resolve()).casefold() == str(b.resolve()).casefold()


def stream_channel_defaults(raw: Any) -> dict[str, StreamPolicy]:
    """Coerce ``stream.channel_defaults`` to ``channel -> StreamPolicy``.

    Empty/missing keeps the shipped defaults (imessage + web rich). Each spec
    fills unlisted fields from the policy defaults (off).

    Args:
        raw: The raw ``stream.channel_defaults`` mapping.

    Returns:
        The policy by channel name.

    Raises:
        ConfigError: If a channel's spec is invalid, such as a bad ``results``
            mode, which is named rather than silently killing live results.
    """
    if not raw:
        return dict(DEFAULT_CHANNEL_DEFAULTS)
    out: dict[str, StreamPolicy] = {}
    for channel, spec in mapping(raw, "stream.channel_defaults").items():
        key = f"stream.channel_defaults.{channel}"
        try:
            out[str(channel)] = StreamPolicy.from_dict(mapping(spec, key))
        except ValueError as exc:
            raise ConfigError(f"{key}: {exc}") from exc
    return out


def list_problem(allow: Sequence[str], deny: Sequence[str]) -> str | None:
    """Why a pair of allow and deny lists cannot be honoured, if it can't.

    Args:
        allow: The allow globs.
        deny: The deny globs.

    Returns:
        The reason (a pattern in both lists, or a deny glob matching
        ``send_msg``), or None when the lists are fine.
    """
    if shared := sorted(set(allow) & set(deny)):
        return f"{', '.join(shared)} in both allow and deny"
    if any(fnmatch.fnmatchcase(PARENT_TOOL, pattern) for pattern in deny):
        return f"{PARENT_TOOL} can't be denied: a subagent needs it to reach its parent"
    return None


def tool_profiles(raw: Any) -> dict[str, ToolProfile]:
    """Coerce ``tool_profiles``, the permission groups by name.

    Args:
        raw: The raw ``tool_profiles`` mapping.

    Returns:
        The profiles by name.

    Raises:
        ConfigError: If it is not a mapping, or an entry is bad
            (:func:`tool_profile`).
    """
    entries = mapping(raw, "tool_profiles").items()
    return {str(name): tool_profile(str(name), spec) for name, spec in entries}


def tool_profile(name: str, spec: Any) -> ToolProfile:
    """Coerce one ``tool_profiles`` entry: its ``allow`` and ``deny`` glob lists.

    Its ``color`` is only for the web page, so a bad one is not looked at. A bad
    ``permissions`` block is logged and read as its narrowest value.

    Args:
        name: The entry's name.
        spec: Its raw value.

    Returns:
        The profile.

    Raises:
        ConfigError: If the entry is not a mapping, has a key other than
            ``allow``/``deny``/``color``/``permissions``, a list that is not a
            list of names, a pattern in both lists, a deny of ``send_msg``, or is
            named ``readonly``, or ``texting`` or ``full`` with no ``allow``.
    """
    key = f"tool_profiles.{name}"
    if name == READONLY:
        raise ConfigError(f"{key}: {name} is built in and can't be redefined")
    spec = mapping(spec, key)
    if unknown := set(spec) - {"allow", "deny", "color", "permissions"}:
        raise ConfigError(f"{key}: unknown key {', '.join(sorted(map(str, unknown)))}")
    allow, deny = _names(spec.get("allow"), key), _names(spec.get("deny"), key)
    if problem := list_problem(allow, deny):
        raise ConfigError(f"{key}: {problem}")
    if name in (TEXTING, FULL) and not allow:
        whose = "chats with others" if name == TEXTING else "the owner's chats"
        raise ConfigError(
            f"{key}: {name} is the permission group {whose} use, so it needs an allow"
        )
    permissions, problem = read_permissions(spec.get("permissions", {}))
    if problem:
        logger.warning("%s: %s", key, problem)
    return ToolProfile(allow, deny, permissions)


def _names(value: Any, key: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(v, str) and v for v in value):
        return tuple(value)
    raise ConfigError(f"{key}: allow and deny must be a list of tool names or globs")


def always_scope(raw: Any) -> dict[str, AlwaysScope]:
    """Coerce ``gate.always_scope``: per tool, argument names or a scope hook.

    Args:
        raw: The raw ``gate.always_scope`` mapping.

    Returns:
        The scopes by tool name.

    Raises:
        ConfigError: If a tool's entry is neither a non-empty list of argument
            names nor ``{hook: <package>}``.
    """
    # Refused rather than dropped: a scope that failed to load would leave the
    # tool's "always" covering every call.
    out: dict[str, AlwaysScope] = {}
    for name, spec in mapping(raw, "gate.always_scope").items():
        if isinstance(spec, list) and spec and all(_named(arg) for arg in spec):
            out[str(name)] = AlwaysScope(args=tuple(spec))
        elif isinstance(spec, dict) and set(spec) == {"hook"} and _named(spec["hook"]):
            out[str(name)] = AlwaysScope(hook=spec["hook"])
        else:
            raise ConfigError(
                f"gate.always_scope.{name} must be a list of argument names or "
                f"{{hook: <package>}} — got {spec!r}"
            )
    return out


def _named(value: Any) -> bool:
    return isinstance(value, str) and bool(value)
