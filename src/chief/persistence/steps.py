"""The database's upgrade steps, run at boot by ``chief.persistence.db``."""

from collections.abc import Callable

from sqlalchemy import Connection

#: ``(version, step)`` in order, numbered from 2: version 1 is ``baseline.sql``.
#: A released step is never changed. docs/OPERATIONS.md says how to add one.
STEPS: list[tuple[int, Callable[[Connection], None]]] = []
