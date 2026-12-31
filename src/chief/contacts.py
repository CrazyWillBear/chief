"""Owner-curated handle -> display name roster (``<data_dir>/contacts.yaml``).

Channels only carry raw handles (a phone number, an email). Monitor wakes add
the roster name beside the handle so a session can tell who is talking, and the
web page names one-to-one chats and group members by it. The handle stays the
identity everywhere (scoping, owner checks); the name is a label only, and it
comes from a file chief and the owner write, never from the message itself.
Read on every lookup so an edit applies without a restart.
"""

import logging
from collections.abc import Iterable
from pathlib import Path

import yaml

from chief.policy import normalize_handle

logger = logging.getLogger(__name__)

#: The roster's file name in the data dir.
CONTACTS_NAME = "contacts.yaml"


class Roster:
    """Looks up display names for handles in the contacts file."""

    def __init__(self, path: Path) -> None:
        """Point the roster at its file; nothing is read until a lookup.

        Args:
            path: The ``contacts.yaml`` file.
        """
        self._path = path
        self._warned = False

    def _load(self) -> dict[str, str]:
        try:
            raw = yaml.safe_load(self._path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, yaml.YAMLError) as err:
            if not self._warned:
                logger.warning("contacts roster %s unreadable: %s", self._path, err)
                self._warned = True
            return {}
        self._warned = False
        if not isinstance(raw, dict):
            return {}
        return {
            normalize_handle(str(k)): str(v).strip()
            for k, v in raw.items()
            if v is not None and str(v).strip()
        }

    def names_for(self, handles: Iterable[str]) -> dict[str, str]:
        """Look up the roster names for several handles, reading the file once.

        Args:
            handles: Raw channel handles (phone numbers, emails).

        Returns:
            The display name of each listed handle, keyed by the handle as given.
            Empty and unlisted handles are left out.
        """
        roster = self._load()
        keys = {h: normalize_handle(h) for h in handles if h}
        return {h: roster[k] for h, k in keys.items() if k in roster}

    def name_for(self, handle: str) -> str | None:
        """Look up the roster name for a handle, re-reading the file each time.

        Args:
            handle: A raw channel handle (phone number, email).

        Returns:
            The display name, or None for an empty or unlisted handle.
        """
        return self.names_for([handle]).get(handle)
