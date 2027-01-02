"""The plain settings a reload sets live, and what its card says of each.

``chief.boot.reload_settings`` sets them.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from chief.classifier_files import instance_registry
from chief.classifier_models import SCREEN_CLASSIFIER
from chief.config import (
    AliasSpec,
    BackendSpec,
    ClassifierSettings,
    Config,
    ProfileSpec,
)
from chief.config.load import yaml_key
from chief.cron.timing import parse_quiet_hours, validate_spec
from chief.mcpclient.config import mask_url
from chief.policy import StreamPolicy
from chief.provider.model_names import ModelNames

#: The Config fields among them.
SETTINGS = (
    "budget_cap_usd",
    "budget_warn_ratio",
    "quiet_hours",
    "compaction_ratio",
    "compaction_limit",
    "compaction_keep_chat",
    "compaction_keep_recent",
    "compaction_trim_tool_tokens",
    "compaction_note_max_tokens",
    "compaction_prompt_file",
    "compaction_message_budget",
    "compaction_windows",
    "compaction_default_window",
    "compaction_idle_global_s",
    "compaction_idle_default_s",
    "squads_max_members",
    "squads_max_concurrent",
    "squads_max_subagents",
    "squads_quiet_minutes",
    "squads_outside_wakes_per_hour",
    "peers_loop_warn_count",
    "peers_loop_window_s",
    "subagents_idle_timeout_s",
    "shell_timeout_seconds",
    "shell_output_limit",
    "stream_channel_defaults",
    "typesafe_screen_threshold",
    "update_schedule",
    "models",
    "temperature",
    "default_effort",
    "model_profiles",
    "default_profile",
    "profile_notices",
    "classifiers",
    "provider_aliases",
    "provider_backends",
    "provider_base_url",
    "openrouter_api_key",
    "typesafe_api_key",
    "typesafe_base_url",
    "typesafe_model",
    "typesafe_usd_per_mtok",
    "typesafe_timeout_s",
)
# With profiles, these only repeat the default one.
_MIRRORED = ("default_effort", "compaction_limit", "compaction_ratio")
# A line says only that these changed: no value, prefix or length.
_KEYS = ("openrouter_api_key", "typesafe_api_key")


def _quiet_minutes(raw: str) -> set[int]:
    """The minutes of the day inside the quiet hours."""
    if (window := parse_quiet_hours(raw)) is None:
        return set()
    start, end = (t.hour * 60 + t.minute for t in window)
    return {m % 1440 for m in range(start, end if start <= end else end + 1440)}


# What a change loosens, "" for nothing, None where there is no rule for it.
_Rule = Callable[[Any, Any], str | None]
_CHECK = "check this one"
_REFUSED = "turns over the budget are then refused"
_REPLACES = "replaces the schedule there is now, also if it was changed since"


def _raised(why: str) -> _Rule:
    return lambda old, new: why if new > old else ""


def _cap(old: float, new: float) -> str:
    if not old:  # there was no cap
        return ""
    if not new:
        return "there is no spending cap"
    return "more can be spent" if new > old else ""


def _quiet(old: str, new: str) -> str:
    if _quiet_minutes(old) - _quiet_minutes(new):
        return "scheduled prompts can wake it at times that were quiet"
    return ""


def _threshold(old: float, new: float) -> str:
    # Text scoring at or above it is flagged, so a higher one lets more through.
    return f"{'less' if new > old else 'more'} is flagged as a prompt injection"


def _guard(old: StreamPolicy | None, new: StreamPolicy | None) -> str | None:
    if old and old.send_guard and not (new and new.send_guard):
        return "sends are no longer guarded"
    return None


def _sent(what: str) -> _Rule:
    return lambda old, new: f"{what} are sent there"


def _cheaper(old: float, new: float) -> str | None:
    return "less is counted against the budget" if new < old else None


# A setting without one is always to be checked, as is a change its rule passes over.
_RULES: dict[str, _Rule] = {
    "budget_cap_usd": _cap,
    "budget_warn_ratio": _raised("you are warned later"),
    "quiet_hours": _quiet,
    "shell_timeout_seconds": _raised("a command can run longer"),
    "shell_output_limit": _raised("more of a command's output reaches the model"),
    "typesafe_screen_threshold": _threshold,
    "stream_channel_defaults": _guard,
    "provider_base_url": _sent("chats and the key"),
    "typesafe_base_url": _sent("screened text and the key"),
    "typesafe_usd_per_mtok": _cheaper,
    "squads_max_members": _raised("more members join without asking you"),
    "squads_max_concurrent": _raised("more squad turns run at once"),
    "squads_max_subagents": _raised("squad members can run more subagents"),
    "squads_outside_wakes_per_hour": _raised(
        "outside members can wake their leader more often"
    ),
    "peers_loop_warn_count": _raised("a loop between chats is flagged later"),
}


def setting_lines(
    old: Config, new: Config, chats: Sequence[tuple[str, str]] = ()
) -> list[str]:
    """Say on the card what changes in each setting.

    Args:
        old: What chief runs on.
        new: What config.yaml says now.
        chats: Each chat with a model of its own, and that model.

    Returns:
        ``key: old -> new`` for each changed one, a mapping's entry by entry, with
        what it loosens or that it is to be checked. A key reads only as changed.

    Raises:
        ValueError: If a changed update schedule is no schedule.
    """
    lines = []
    for name in SETTINGS:
        was, now = getattr(old, name), getattr(new, name)
        if new.model_profiles:
            if name in _MIRRORED:
                continue
            if name == "models":
                was, now = ({**m, "default": ""} for m in (was, now))
        if was == now:
            continue
        key = yaml_key(name)
        if name == "update_schedule":
            lines.append(_schedule_line(key, was, new))
        elif name in _KEYS:
            lines.append(f"{key}: changed: {_CHECK}")
        elif name == "classifiers":
            lines += _classifier_lines(old, new)
        elif name == "typesafe_screen_threshold" and _screen_held(new) is not None:
            held = f'{yaml_key("classifiers")}."{SCREEN_CLASSIFIER}".threshold'
            lines.append(_change(key, was, now, f"unused while {held} is set"))
        elif name == "provider_aliases":
            lines += _alias_lines(old, new, chats)
        elif name == "profile_notices":
            lines += [notice for notice in now if notice not in was]
        elif name == "provider_backends":
            lines += _backend_lines(old, new)
        elif isinstance(was, Mapping):
            lines += [
                _line(
                    f"{key}.{json.dumps(entry)}", name, was.get(entry), now.get(entry)
                )
                for entry in sorted({*was, *now})
                if was.get(entry) != now.get(entry)
            ]
        else:
            lines.append(_line(key, name, was, now))
    return lines


def _line(key: str, name: str, was: Any, now: Any) -> str:
    rule = _RULES.get(name)
    why = None if rule is None else rule(was, now)
    if key == 'models."downgrade"' and now is None:
        why = _REFUSED
    why = _CHECK if why is None else why
    return _change(
        key, was, now, why, _address if name.endswith("_base_url") else _shown
    )


def _change(
    key: str,
    was: Any,
    now: Any,
    why: str,
    shown: Callable[[Any], str] | None = None,
) -> str:
    show = shown or _shown
    line = f"{key}: {show(was)} -> {show(now)}"
    return f"{line}: {why}" if why else line


def _screen_held(config: Config) -> float | None:
    """The screen's threshold from ``classifiers``, which beats ``typesafe``'s."""
    entry = config.classifiers.get(SCREEN_CLASSIFIER)
    return None if entry is None else entry.threshold


def _classifier_lines(old: Config, new: Config) -> list[str]:
    """Say what becomes of each classifier's own model and thresholds."""
    registry = instance_registry(new.classifiers_dir, new.packages_dir)
    lines = []
    for name in sorted({*old.classifiers, *new.classifiers}):
        was = old.classifiers.get(name, ClassifierSettings())
        now = new.classifiers.get(name, ClassifierSettings())
        entry = f"{yaml_key('classifiers')}.{json.dumps(name)}"
        if was.model != now.model:
            lines.append(_change(f"{entry}.model", was.model, now.model, _CHECK))
        if was.threshold != now.threshold:
            why = _CHECK
            if name == SCREEN_CLASSIFIER:
                before, after = (
                    c.typesafe_screen_threshold if s.threshold is None else s.threshold
                    for c, s in ((old, was), (new, now))
                )
                if before != after:
                    why = _threshold(before, after)
            key = f"{entry}.threshold"
            lines.append(_change(key, was.threshold, now.threshold, why))
        if was.thresholds == now.thresholds:
            continue
        # What a check is held to with no threshold of its own here: its file's.
        definition = registry.get(name)
        file = {c.name: c.threshold for c in definition.checks} if definition else {}
        for check in sorted({*was.thresholds, *now.thresholds}):
            a, b = was.thresholds.get(check), now.thresholds.get(check)
            if a == b:
                continue
            was_at, now_at = (file.get(check) if s is None else s for s in (a, b))
            why = _CHECK
            if was_at is not None and now_at is not None and was_at != now_at:
                # A check trips at or above it, so a higher one lets more through.
                more = "more" if now_at > was_at else "less"
                why = f"{more} gets through this check"
            key = f"{entry}.thresholds.{json.dumps(check)}"
            lines.append(_change(key, a, b, why))
    return lines


def _alias_lines(
    old: Config, new: Config, chats: Sequence[tuple[str, str]]
) -> list[str]:
    """Say what each changed alias does to where chats are sent."""
    lines = []
    for name in sorted({*old.provider_aliases, *new.provider_aliases}):
        was, now = old.provider_aliases.get(name), new.provider_aliases.get(name)
        if was == now:
            continue
        on = ", ".join(json.dumps(chat) for chat, model in chats if model == name)
        before, after = _target(name, was), _target(name, now)
        if was is not None and now is None and was.renames(name):
            why = "chats on it use the default model until it is back: "
            why += on or "none now"
            # The roles and classifiers that would go on sending the bare name.
            named = [f"models.{role}" for role, m in new.models.items() if m == name]
            named += [
                f"classifiers.{who}.model"
                for who, own in new.classifiers.items()
                if own.model == name
            ]
            named += [
                f"model_profiles.{profile}.model"
                for profile, spec in new.model_profiles.items()
                if spec.model == name
            ]
            if named:
                why += f"; {', '.join(named)} still names it"
            gone = ModelNames({name})
            if new.models.get("downgrade") == name and gone.lost(name):
                why += f"; {_REFUSED}"
        elif before != after:
            hosts = [
                _address(_base_url(config, backend))
                for config, (backend, _) in ((old, before), (new, after))
            ]
            why = f"chats are sent there: {' -> '.join(hosts)}"
            why += f"; chats on it: {on}" if on else ""
        else:
            why = _CHECK
        entry = f"{yaml_key('provider_aliases')}.{json.dumps(name)}"
        lines.append(f"{entry}: {_alias(was)} -> {_alias(now)}: {why}")
    return lines


def _target(name: str, alias: AliasSpec | None) -> tuple[str, str]:
    """The backend and model id a name is sent to."""
    return ("default", name) if alias is None else (alias.backend, alias.model)


def _base_url(config: Config, backend: str) -> str:
    spec = config.provider_backends.get(backend)
    return config.provider_base_url if spec is None else spec.base_url


def _alias(alias: AliasSpec | None) -> str:
    if alias is None:
        return "unset"
    return json.dumps({k: v for k, v in asdict(alias).items() if v is not None})


def _backend_lines(old: Config, new: Config) -> list[str]:
    lines = []
    for name in sorted({*old.provider_backends, *new.provider_backends}):
        was = old.provider_backends.get(name)
        now = new.provider_backends.get(name)
        entry = f"{yaml_key('provider_backends')}.{json.dumps(name)}"
        if was and now and was.api_key != now.api_key:
            said = "changed"
            if was.key_source != now.key_source:
                source = now.key_source
                said += f", now from {source}" if source else ", now with no key"
            lines.append(f"{entry}.api_key: {said}: {_CHECK}")
        # Compared as written: two addresses may read the same once masked.
        if (was and (was.kind, was.base_url)) == (now and (now.kind, now.base_url)):
            continue
        if now is not None:
            why = f"chats are sent there, {_key_along(now.api_key, now.key_source)}"
        elif was is not None and name == "default":
            # Its chats go back to the plain address and key.
            hosts = f"{_address(was.base_url)} -> {_address(new.provider_base_url)}"
            key = _key_along(new.openrouter_api_key, "openrouter_api_key")
            why = f"chats are sent there: {hosts}, {key}"
        else:
            why = _CHECK
        lines.append(f"{entry}: {_backend(was)} -> {_backend(now)}: {why}")
    return lines


def _key_along(key: str, source: str) -> str:
    """Say whether a key is sent with the chats, naming only where it is from."""
    return f"with the key from {source}" if key else "with no key"


def _backend(spec: BackendSpec | None) -> str:
    """A backend as the card shows it, which never includes its key."""
    return "unset" if spec is None else f"{spec.kind} {_address(spec.base_url)}"


def _address(url: str) -> str:
    return json.dumps(mask_url(url), ensure_ascii=False)


def _schedule_line(key: str, was: str, new: Config) -> str:
    now = new.update_schedule
    line = f"{key}: {_shown(was)} -> {_shown(now)}"
    if not now:
        return (
            f"{line}: removes the schedule there is now, also if it was changed since"
        )
    # A boot only logs a bad one, but here it would take the working one with it.
    try:
        validate_spec(now)
    except ValueError as exc:
        raise ValueError(f"update.schedule: {exc}") from None
    if new.update_autonomy == "off":
        return f"{line}: update.autonomy is off, so no update check is scheduled"
    why = (
        _CHECK
        if was
        else "updates then install by themselves, as update.autonomy allows"
    )
    return f"{line}: {why}; {_REPLACES}"


def _shown(value: object) -> str:
    if value is None:
        return "unset"
    if isinstance(value, ProfileSpec):
        value = {k: v for k, v in asdict(value).items() if v}
    if isinstance(value, StreamPolicy):
        value = value.to_dict()
    return json.dumps(value, default=str)
