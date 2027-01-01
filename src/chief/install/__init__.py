"""Installer + lifecycle plumbing: the code behind the one-line install.

The shell entrypoints (``bootstrap.sh`` → ``install.sh`` → the ``chief``
command) stay deliberately thin; everything with logic worth testing lives
here and is invoked as ``python -m chief.install <command>``:

- :mod:`.wizard` — first-run wizard: owner password (web UI credential),
  OpenRouter API key, and the monthly budget cap.
- :mod:`.account_setup` — chief's own system account.
- :mod:`.service` — the autostart service (launchd on macOS, systemd on Linux)
  behind one :class:`~.service.ServiceManager`.
- :mod:`.commands` — the CLI: ``wizard``, service verbs, ``update``,
  ``uninstall``, ``await-health``, ``web-url``. The database is made and upgraded at
  boot, not here.
"""
