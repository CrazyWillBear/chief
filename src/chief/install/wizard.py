"""The first-run wizard: password, OpenRouter + TypeSafe keys, budget, updates.

Idempotent on re-runs — existing state is kept, never destroyed. Secrets are
one file each under ``secrets/`` (the same files ``chief.config`` reads); the
budget cap and the update schedule are surgical regex edits of one line each in
``config.yaml``, which is still the commented template here: nothing else in it
may change. Every side effect is injectable so the wizard tests without a TTY or
network.
"""

import getpass
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx

from chief.config.write import find_block_key
from chief.install.look import entry, heading, ok, warn

MIN_PASSWORD_LENGTH = 8
KEY_STATUS_URL = "https://openrouter.ai/api/v1/key"

#: Returns None when the key works, else a short error message.
KeyValidator = Callable[[str], str | None]
#: What the wizard offers when the owner accepts scheduled updates: every day
#: at 09:00 UTC. Cron specs are UTC; chief retunes its own schedule later.
DEFAULT_UPDATE_SPEC = "0 9 * * *"


@dataclass
class WizardIO:
    """The wizard's whole terminal surface, injectable for tests."""

    prompt: Callable[[str], str] = input
    prompt_secret: Callable[[str], str] = getpass.getpass
    say: Callable[[str], None] = print


def _write_secret(secrets_dir: Path, name: str, value: str) -> None:
    """Write a secret file readable only by the owner.

    Args:
        secrets_dir: Directory holding secrets; created if missing.
        name: File name of the secret.
        value: The secret text.
    """
    secrets_dir.mkdir(parents=True, exist_ok=True)
    path = secrets_dir / name
    path.write_text(value + "\n")
    path.chmod(0o600)


def password_step(
    secrets_dir: Path, io: WizardIO, *, interactive: bool, env: Mapping[str, str]
) -> str:
    """Set the owner password that guards the web UI.

    Args:
        secrets_dir: Directory holding secrets.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment, which may carry ``CHIEF_OWNER_PASSWORD``.

    Returns:
        ``"set"``, ``"kept"`` or ``"skipped"``.
    """
    if (secrets_dir / "web_password").exists():
        io.say(ok("Web password: already set, kept"))
        return "kept"
    from_env = env.get("CHIEF_OWNER_PASSWORD", "")
    if from_env:
        if len(from_env) < MIN_PASSWORD_LENGTH:
            io.say(warn("Web password: CHIEF_OWNER_PASSWORD is too short, so not set"))
            return "skipped"
        _write_secret(secrets_dir, "web_password", from_env)
        io.say(ok("Web password: set (from CHIEF_OWNER_PASSWORD)"))
        return "set"
    if not interactive:
        io.say(
            warn(
                "Web password: not set. Nobody can log in to the web page until you "
                "run `chief wizard`"
            )
        )
        return "skipped"
    io.say(
        heading(
            "Choose a password for chief's web page",
            "You log in with it in the browser. At least "
            f"{MIN_PASSWORD_LENGTH} characters. Nothing shows as you type.",
        )
    )
    while True:
        password = io.prompt_secret(entry("new web password"))
        if len(password) < MIN_PASSWORD_LENGTH:
            io.say(warn(f"It must be at least {MIN_PASSWORD_LENGTH} characters."))
            continue
        if password != io.prompt_secret(entry("the same again")):
            io.say(warn("Those two are not the same. Try again."))
            continue
        _write_secret(secrets_dir, "web_password", password)
        io.say(ok("Web password: set"))
        return "set"


def key_step(
    secrets_dir: Path,
    io: WizardIO,
    *,
    interactive: bool,
    env: Mapping[str, str],
    validate: KeyValidator,
) -> str:
    """Set the OpenRouter API key used for model calls.

    Args:
        secrets_dir: Directory holding secrets.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment, which may carry ``CHIEF_OPENROUTER_KEY``.
        validate: Checks a key; returns an error message, or ``None`` if it works.

    Returns:
        ``"set"``, ``"kept"`` or ``"skipped"``.
    """
    if (secrets_dir / "openrouter_api_key").exists() or env.get("OPENROUTER_API_KEY"):
        io.say(ok("OpenRouter key: already set, kept"))
        return "kept"
    env_key = env.get("CHIEF_OPENROUTER_KEY", "").strip()
    if env_key:
        error = validate(env_key)
        if error is None:
            _write_secret(secrets_dir, "openrouter_api_key", env_key)
            io.say(ok("OpenRouter key: it works, saved (from CHIEF_OPENROUTER_KEY)"))
            return "set"
        io.say(warn(f"OpenRouter key: CHIEF_OPENROUTER_KEY rejected: {error}"))
        return "skipped"
    if not interactive:
        io.say(
            warn(
                "OpenRouter key: none. Chief can't chat without one: run `chief wizard`"
            )
        )
        return "skipped"
    io.say(
        heading(
            "What is your OpenRouter API key?",
            "Chief needs one to chat. Nothing shows as you type or paste. You make one "
            "at https://openrouter.ai/settings/keys",
        )
    )
    while True:
        key = io.prompt_secret(entry("OpenRouter API key", "skip")).strip()
        if not key:
            io.say(warn("OpenRouter key: skipped. Chief can't chat without one"))
            return "skipped"
        error = validate(key)
        if error is None:
            _write_secret(secrets_dir, "openrouter_api_key", key)
            io.say(ok("OpenRouter key: it works, saved"))
            return "set"
        io.say(warn(f"{error}. Check the key and try again."))


def typesafe_step(
    secrets_dir: Path, io: WizardIO, *, interactive: bool, env: Mapping[str, str]
) -> str:
    """Set the optional TypeSafe key, which lets ``jev`` answer the classifiers.

    Args:
        secrets_dir: Directory holding secrets.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment, which may carry ``CHIEF_TYPESAFE_KEY``.

    Returns:
        ``"set"``, ``"kept"`` or ``"skipped"``.
    """
    if (secrets_dir / "typesafe_api_key").exists() or env.get("TYPESAFE_API_KEY"):
        io.say(ok("TypeSafe key: already set, kept"))
        return "kept"
    key = env.get("CHIEF_TYPESAFE_KEY", "").strip()
    if not key and interactive:
        io.say(
            heading(
                "Do you have a TypeSafe key? (optional)",
                "With one (https://typesafe.ai), the model `jev` judges for chief: it "
                "screens inbound messages and tool output for prompt injection (text "
                "that tries to give chief orders), and answers the other classifiers.",
            )
        )
        key = io.prompt_secret(entry("TypeSafe API key", "skip")).strip()
    if not key:
        # Skipping is first-class, but say so: another model screens less well.
        io.say(
            warn(
                "TypeSafe key: none. models.classifier_backup, else the default model, "
                "screens instead, which is weaker"
            )
        )
        return "skipped"
    _write_secret(secrets_dir, "typesafe_api_key", key)
    io.say(
        ok(
            "TypeSafe key: saved. `jev` answers the classifiers (models.classifier in "
            "config.yaml picks another model)"
        )
    )
    return "set"


def budget_step(
    config_path: Path, io: WizardIO, *, interactive: bool, env: Mapping[str, str]
) -> str:
    """Set ``budget.cap_usd`` in config.yaml.

    Args:
        config_path: The config file to edit in place.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment, which may carry ``CHIEF_BUDGET_CAP``.

    Returns:
        ``"set"``, ``"kept"`` or ``"skipped"``.
    """
    text = config_path.read_text() if config_path.exists() else ""
    match = re.search(r"^(\s*)cap_usd:\s*([\d.]+)\s*$", text, re.M)
    if match is None:
        io.say(warn("Monthly limit: no cap_usd line in config.yaml, so not set"))
        return "skipped"
    if float(match.group(2)) > 0:
        io.say(ok(f"Monthly limit: already ${match.group(2)}, kept"))
        return "kept"
    raw = env.get("CHIEF_BUDGET_CAP", "").strip()
    if not raw and interactive:
        io.say(
            heading(
                "How much may chief spend on OpenRouter each month?",
                "Chief tells you when it passes 80% of that.",
            )
        )
        raw = io.prompt(entry("dollars per month", "no limit")).strip()
    if not raw:
        io.say(ok("Monthly limit: none (budget.cap_usd in config.yaml sets one)"))
        return "skipped"
    try:
        cap = float(raw)
    except ValueError:
        io.say(warn(f"Monthly limit: {raw!r} is not a number, so not set"))
        return "skipped"
    updated = (
        text[: match.start()]
        + f"{match.group(1)}cap_usd: {cap:g}"
        + text[match.end() :]
    )
    config_path.write_text(updated)
    io.say(ok(f"Monthly limit: ${cap:g}"))
    return "set"


def update_step(
    config_path: Path, io: WizardIO, *, interactive: bool, env: Mapping[str, str]
) -> str:
    """Set the schedule on which chief updates itself to the newest release.

    Args:
        config_path: The config file to edit in place.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment, which may carry ``CHIEF_UPDATE_SCHEDULE``.

    Returns:
        ``"set"``, ``"kept"`` or ``"skipped"``.
    """
    # Only the schedule is asked about: ``update.autonomy`` ships at the safe
    # ``clean-only`` default (apply clean updates, ask before a collision).
    text = config_path.read_text() if config_path.exists() else ""
    match = find_block_key(text, "update", "schedule")
    if match is None:
        io.say(warn("Updates: no update.schedule line in config.yaml, so not set"))
        return "skipped"
    if match.group(2).strip() not in ("", '""', "''"):
        io.say(ok(f"Updates: already scheduled ({match.group(2).strip()}), kept"))
        return "kept"
    spec = env.get("CHIEF_UPDATE_SCHEDULE", "").strip()
    if not spec and interactive:
        io.say(
            heading(
                "Should chief update itself?",
                "It then looks for a new release every day at 09:00 UTC, switches to "
                "it and restarts.",
            )
        )
        answer = io.prompt(entry("daily updates, y or n", "y")).strip().lower()
        spec = DEFAULT_UPDATE_SPEC if answer in ("", "y", "yes") else ""
    if not spec:
        io.say(ok("Updates: only when you ask (update.schedule in config.yaml)"))
        return "skipped"
    updated = (
        text[: match.start()]
        + f'{match.group(1)}schedule: "{spec}"'
        + text[match.end() :]
    )
    config_path.write_text(updated)
    io.say(ok(f"Updates: scheduled ({spec}, UTC)"))
    return "set"


def _validate_openrouter_key(key: str) -> str | None:
    """Check a key with one real key-status call against OpenRouter.

    Args:
        key: The OpenRouter API key.

    Returns:
        An error message, or ``None`` when the key works.
    """
    try:
        response = httpx.get(
            KEY_STATUS_URL, headers={"Authorization": f"Bearer {key}"}, timeout=10
        )
    except httpx.HTTPError as exc:
        return f"could not reach OpenRouter ({exc})"
    return None if response.status_code == 200 else "OpenRouter rejected the key"


@dataclass(frozen=True)
class WizardResult:
    """What each step did: ``set`` / ``kept`` / ``skipped``.

    Attributes:
        password: Outcome of the owner-password step.
        model_auth: Outcome of the OpenRouter-key step.
        screen: Outcome of the TypeSafe-key step.
        budget: Outcome of the budget-cap step.
        auto_update: Outcome of the update-schedule step.
    """

    password: str
    model_auth: str
    screen: str
    budget: str
    auto_update: str


def run_wizard(
    *,
    secrets_dir: Path,
    config_path: Path,
    io: WizardIO,
    interactive: bool,
    env: Mapping[str, str],
    validate: KeyValidator = _validate_openrouter_key,
) -> WizardResult:
    """Run the five wizard steps in order.

    Headless installs drive them via ``CHIEF_OWNER_PASSWORD``,
    ``CHIEF_OPENROUTER_KEY``, ``CHIEF_TYPESAFE_KEY``, ``CHIEF_BUDGET_CAP`` and
    ``CHIEF_UPDATE_SCHEDULE``.

    Args:
        secrets_dir: Directory holding secrets.
        config_path: The config file to edit in place.
        io: The wizard's terminal surface.
        interactive: Whether a human can be prompted.
        env: Environment carrying the headless variables.
        validate: Checks an OpenRouter key.

    Returns:
        What each step did.
    """
    return WizardResult(
        password=password_step(secrets_dir, io, interactive=interactive, env=env),
        model_auth=key_step(
            secrets_dir, io, interactive=interactive, env=env, validate=validate
        ),
        screen=typesafe_step(secrets_dir, io, interactive=interactive, env=env),
        budget=budget_step(config_path, io, interactive=interactive, env=env),
        auto_update=update_step(config_path, io, interactive=interactive, env=env),
    )
