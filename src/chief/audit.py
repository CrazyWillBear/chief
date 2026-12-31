"""Append-only audit log: every tool call and gate decision, as JSONL.

Non-negotiable for debugging an agent that changes itself — if it did something,
the line is here.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

#: The log's file name in the data dir.
AUDIT_NAME = "audit.jsonl"


class AuditLog:
    """Appends one JSON line per recorded action."""

    def __init__(self, path: Path) -> None:
        """Open the log, creating its parent directory.

        Args:
            path: JSONL file entries are appended to.
        """
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, kind: str, **data: object) -> None:
        """Append one timestamped entry.

        Args:
            kind: Name of the action being recorded.
            **data: Free-form fields stored alongside it.
        """
        entry = {"ts": datetime.now(UTC).isoformat(), "kind": kind, **data}
        with self._path.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def since(self, kind: str, cutoff: datetime) -> list[dict[str, object]]:
        """Return the entries of one kind recorded at or after a time.

        Args:
            kind: The action name to match.
            cutoff: Earliest time to include; timezone-aware.

        Returns:
            The matching entries, oldest first.
        """
        if not self._path.is_file():
            return []
        # ponytail: reads the whole file on every call; a per-kind index or a tail
        # read is the upgrade once the log is big enough for this to show.
        marker = f'"kind": {json.dumps(kind)}'
        found: list[dict[str, object]] = []
        for line in self._path.read_text(errors="replace").splitlines():
            if marker not in line:
                continue
            # A line a crash tore, or one without a usable kind and time, is skipped.
            try:
                entry = json.loads(line)
                if (
                    entry["kind"] == kind
                    and datetime.fromisoformat(entry["ts"]) >= cutoff
                ):
                    found.append(entry)
            except (ValueError, KeyError, TypeError):
                continue
        return found
