"""The config errors a start would hit, found from config alone before anything stops.

Starting chief builds the provider, parses the quiet hours and expands the
shell's blocked folders. Doing the same here lets a restart or an update refuse
a config that would leave chief down. Nothing connects anywhere, and no model key
is required: chief starts without one.
"""

from pathlib import Path

from chief.config import Config, ConfigError, load_config
from chief.cron.timing import parse_quiet_hours
from chief.provider.factory import build_provider
from chief.tools.shell.sandbox import blocked_dirs


def check_startable(path: Path = Path("config.yaml")) -> Config:
    """Load the config and build what a start would build from it.

    Args:
        path: The config file.

    Returns:
        The loaded config.

    Raises:
        ConfigError: If a value fails to load, an alias names an unknown backend,
            or a shell folder cannot be expanded.
        ValueError: If the quiet hours are not ``HH:MM-HH:MM``.
    """
    config = load_config(path)
    build_provider(config)
    parse_quiet_hours(config.quiet_hours)
    try:
        blocked_dirs(config.shell_blocked_paths, config.shell_unblocked_paths)
    except RuntimeError as exc:
        raise ConfigError(
            f"shell.blocked_paths / shell.unblocked_paths: {exc}"
        ) from exc
    return config
