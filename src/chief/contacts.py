"""Owner-curated handle -> display name roster (``<data_dir>/contacts.yaml``).

Channels only carry raw handles (a phone number, an email). Monitor wakes add
the roster name beside the handle so a session can tell who is talking, and the
web page names one-to-one chats and group members by it. The handle stays the
identity everywhere (scoping, owner checks); the name is a label only, and it
comes from a file chief and the owner write, never from the message itself.
Read on every lookup so an edit applies without a restart. A name is added as one
line at the end, so what the owner wrote there stays as they wrote it.
"""

import json
import logging
from collections.abc import Iterable
from pathlib import Path

import yaml

from chief.policy import normalize_handle
from chief.private_file import write_private
from chief.tools.nofollow import read_no_link

logger = logging.getLogger(__name__)

#: The roster's file name in the data dir.
CONTACTS_NAME = "contacts.yaml"


def _raw(text: str) -> dict[str, str]:
    """Read a contacts file's entries exactly as written; ValueError if it has none.

    Every value stays text here, so an unquoted ``+1555…`` keeps its ``+``.
    """
    try:
        entries = yaml.load(text, Loader=yaml.BaseLoader) or {}
    except yaml.YAMLError as err:
        raise ValueError(str(err)) from err
    if not isinstance(entries, dict):
        raise ValueError("it is not a list of handles and names")
    return {str(handle): str(name) for handle, name in entries.items()}


def _line(handle: str, name: str) -> str:
    """One contact as a line of the file, both parts quoted."""
    return ": ".join(json.dumps(part, ensure_ascii=False) for part in (handle, name))


def _same_name(name: str) -> str:
    """A name in comparable form: any case, any spacing."""
    return " ".join(name.split()).casefold()


class Roster:
    """Looks up display names for handles in the contacts file, and adds them."""

    def __init__(self, path: Path) -> None:
        """Point the roster at its file; nothing is read until a lookup.

        Args:
            path: The ``contacts.yaml`` file.
        """
        self._path = path
        self._warned = False

    def _text(self) -> str:
        # The shell writes this folder, so no link there is followed.
        return read_no_link(self._path).decode("utf-8")

    def _load(self) -> dict[str, str]:
        try:
            raw = yaml.safe_load(self._text()) or {}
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

    def handles_named(self, name: str) -> list[str]:
        """Find the handles a name is given to, ignoring case and spacing.

        Args:
            name: A contact's display name.

        Returns:
            Each such handle as the file writes it, in file order; empty for an
            unreadable file.
        """
        try:
            entries = _raw(self._text())
        except (OSError, ValueError):
            return []
        wanted = _same_name(name)
        return [h for h, known in entries.items() if _same_name(known) == wanted]

    def add(self, handle: str, name: str) -> None:
        """Name a handle, as a new last line of the file.

        Args:
            handle: A raw channel handle (phone number, email) with no name yet.
            name: Its display name.

        Raises:
            OSError: The file can't be read, written or take a new line; it is left
                as it was.
        """
        try:
            text = self._text()
        except FileNotFoundError:
            text = ""
        except ValueError as err:
            raise self._refusal(err) from err
        try:
            before = _raw(text)
            if not before:
                # An empty ``{}`` would make the new line a syntax error.
                kept = [li for li in text.splitlines() if li.lstrip().startswith("#")]
                text = "".join(f"{li}\n" for li in kept)
            if text and not text.endswith("\n"):
                text += "\n"
            text += f"{_line(handle, name)}\n"
            if _raw(text) != {**before, handle: name}:
                raise ValueError("a new line would change other entries")
        except ValueError as err:
            raise self._refusal(err) from err
        self._write(text)

    def remove(self, handle: str, name: str) -> None:
        """Take out the line :meth:`add` wrote for a handle.

        Args:
            handle: The handle it was given.
            name: The name it was given.

        Raises:
            OSError: The line is not there as it was written, or the file can't be
                read or written; it is left as it was.
        """
        try:
            lines = self._text().splitlines(keepends=True)
            at = lines.index(f"{_line(handle, name)}\n")
        except ValueError as err:
            raise OSError(f"the line for {handle} in {self._path} changed") from err
        self._write("".join(lines[:at] + lines[at + 1 :]))

    def _refusal(self, err: ValueError) -> OSError:
        return OSError(f"{self._path} can't take a new contact, fix it first: {err}")

    def _write(self, text: str) -> None:
        mode = self._path.stat().st_mode & 0o777 if self._path.exists() else 0o600
        write_private(self._path, text.encode(), mode, follow_link=False)
