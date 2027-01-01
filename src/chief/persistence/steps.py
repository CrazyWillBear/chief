"""The database's upgrade steps, run at boot by ``chief.persistence.db``."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import Connection

log = logging.getLogger(__name__)

# What a gone squad or post can have left behind; posts go before their wakes.
_ORPHANS = (
    ("squad_members", "squad_id NOT IN (SELECT id FROM squads)"),
    ("squad_tasks", "squad_id NOT IN (SELECT id FROM squads)"),
    ("squad_posts", "squad_id NOT IN (SELECT id FROM squads)"),
    ("squad_readers", "squad_id NOT IN (SELECT id FROM squads)"),
    ("squad_wakes", "post_id NOT IN (SELECT id FROM squad_posts)"),
)

# What a gone chat can have left behind. It is kept; the log says how much there is.
_KEPT = (
    ("messages", "thread_key NOT IN (SELECT thread_key FROM sessions)"),
    ("peer_messages", "recipient NOT IN (SELECT thread_key FROM sessions)"),
)

# Each column that may name a squad after it is gone, as ``<id>@<made>``.
_SQUAD_KEYS = (
    ("squad_worktrees", "squad_key"),
    ("finished_sessions", "squad_key"),
    ("squad_direct_log", "squad_key"),
    ("spend", "squad"),
    ("peer_messages", "squad_key"),
    ("sidebar_places", '"key"'),
)


def _rebuild(conn: Connection, table: str, columns: str, body: str) -> None:
    """Make ``table`` again as ``body``, with its rows in the order they were in."""
    conn.exec_driver_sql(f"CREATE TABLE new_{table} ({body})")
    # Member order falls back on the row order.
    conn.exec_driver_sql(
        f"INSERT INTO new_{table} ({columns}) "
        f"SELECT {columns} FROM {table} ORDER BY rowid"
    )
    conn.exec_driver_sql(f"DROP TABLE {table}")
    conn.exec_driver_sql(f"ALTER TABLE new_{table} RENAME TO {table}")


def _enforce_squad_links(conn: Connection) -> None:
    """Delete what gone squads left, link the rest, and stop reusing two kinds of id."""
    for table, orphaned in _ORPHANS:
        gone = conn.exec_driver_sql(f"DELETE FROM {table} WHERE {orphaned}").rowcount
        log.info("schema: deleted %d rows of %s whose squad is gone", gone, table)
    for table, orphaned in _KEPT:
        query = f"SELECT count(*) FROM {table} WHERE {orphaned}"
        kept = conn.exec_driver_sql(query).scalar_one()
        log.info("schema: kept %d rows of %s whose chat is gone", kept, table)

    _rebuild(
        conn,
        "squads",
        "id, name, leader, leader_made, stopped, repo, landing, limit_usd, origin, "
        "members_talk, permission_groups, owner_read, created_at",
        """
        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        name VARCHAR NOT NULL,
        leader VARCHAR NOT NULL,
        leader_made BOOLEAN NOT NULL,
        stopped BOOLEAN,
        repo VARCHAR,
        landing VARCHAR,
        limit_usd FLOAT,
        origin VARCHAR,
        members_talk BOOLEAN,
        permission_groups JSON,
        owner_read INTEGER,
        created_at DATETIME NOT NULL,
        UNIQUE (name),
        UNIQUE (leader)
        """,
    )
    _rebuild(
        conn,
        "schedules",
        "id, description, spec, wake_channel, wake_thread, prompt, command, enabled, "
        "fresh, made_by, kept, created_at",
        """
        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        description VARCHAR NOT NULL,
        spec VARCHAR NOT NULL,
        wake_channel VARCHAR NOT NULL,
        wake_thread VARCHAR NOT NULL,
        prompt VARCHAR NOT NULL,
        command VARCHAR,
        enabled BOOLEAN NOT NULL,
        fresh BOOLEAN,
        made_by VARCHAR,
        kept BOOLEAN,
        created_at DATETIME NOT NULL
        """,
    )
    _rebuild(
        conn,
        "squad_members",
        'thread_key, squad_id, made, "temporary", place, created_at',
        """
        thread_key VARCHAR NOT NULL,
        squad_id INTEGER NOT NULL,
        made BOOLEAN NOT NULL,
        "temporary" BOOLEAN,
        place INTEGER,
        created_at DATETIME NOT NULL,
        PRIMARY KEY (thread_key),
        FOREIGN KEY(squad_id) REFERENCES squads (id) ON DELETE CASCADE
        """,
    )
    _rebuild(
        conn,
        "squad_tasks",
        "squad_id, number, name, description, status, result, depends_on, assignees, "
        "reminded, branches, notes",
        """
        squad_id INTEGER NOT NULL,
        number INTEGER NOT NULL,
        name VARCHAR NOT NULL,
        description VARCHAR NOT NULL,
        status VARCHAR NOT NULL,
        result VARCHAR NOT NULL,
        depends_on JSON NOT NULL,
        assignees JSON NOT NULL,
        reminded BOOLEAN NOT NULL,
        branches JSON,
        notes JSON,
        PRIMARY KEY (squad_id, number),
        FOREIGN KEY(squad_id) REFERENCES squads (id) ON DELETE CASCADE
        """,
    )
    _rebuild(
        conn,
        "squad_posts",
        'id, "key", squad_id, author, label, text, created_at',
        """
        id INTEGER NOT NULL,
        "key" VARCHAR NOT NULL,
        squad_id INTEGER NOT NULL,
        author VARCHAR,
        label VARCHAR NOT NULL,
        text VARCHAR NOT NULL,
        created_at FLOAT NOT NULL,
        PRIMARY KEY (id),
        UNIQUE ("key"),
        FOREIGN KEY(squad_id) REFERENCES squads (id) ON DELETE CASCADE
        """,
    )
    _rebuild(
        conn,
        "squad_readers",
        'thread_key, squad_id, "read"',
        """
        thread_key VARCHAR NOT NULL,
        squad_id INTEGER NOT NULL,
        "read" INTEGER NOT NULL,
        PRIMARY KEY (thread_key),
        FOREIGN KEY(squad_id) REFERENCES squads (id) ON DELETE CASCADE
        """,
    )
    _rebuild(
        conn,
        "squad_wakes",
        "post_id, thread_key, label, read_at",
        """
        post_id INTEGER NOT NULL,
        thread_key VARCHAR NOT NULL,
        label VARCHAR NOT NULL,
        read_at FLOAT,
        PRIMARY KEY (post_id, thread_key),
        FOREIGN KEY(post_id) REFERENCES squad_posts (id) ON DELETE CASCADE
        """,
    )
    for table, column in (
        ("squad_members", "squad_id"),
        ("squad_posts", "squad_id"),
        ("squad_readers", "squad_id"),
        ("squad_wakes", "thread_key"),
    ):
        conn.exec_driver_sql(f"CREATE INDEX ix_{table}_{column} ON {table} ({column})")

    # A squad deleted before now may have had a higher id than any there is.
    named = " UNION ALL ".join(
        f"SELECT {column} AS k FROM {table}" for table, column in _SQUAD_KEYS
    )
    conn.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name = 'squads'")
    conn.exec_driver_sql(
        "INSERT INTO sqlite_sequence (name, seq) "
        "SELECT 'squads', coalesce(max(n), 0) FROM ("
        "SELECT id AS n FROM squads UNION ALL "
        f"SELECT CAST(k AS INTEGER) FROM ({named}) "
        "WHERE k GLOB '[0-9]*@????-??-??T*')"
    )


# Each column that held epoch seconds.
_EPOCHS = (
    ("peer_messages", "created_at"),
    ("peer_messages", "delivered_at"),
    ("squad_posts", "created_at"),
    ("squad_wakes", "read_at"),
    ("finished_sessions", "finished_at"),
    ("squad_direct_log", "created_at"),
)

# Columns older releases left behind, which no SQL reads. None has an index or a
# constraint that would keep sqlite from dropping it.
_UNUSED = (
    ("sessions", "model_override"),
    ("sessions", "effort_override"),
    ("sessions", "mcp_tools"),
    ("sessions", "mcp_hidden"),
    ("open_cards", "question"),
)


def _declare_times(conn: Connection) -> None:
    """Make the tables with epoch columns again, declaring them DATETIME."""
    _rebuild(
        conn,
        "finished_sessions",
        "thread_key, squad_key, squad_name, leader, finished_at",
        """
        thread_key VARCHAR NOT NULL,
        squad_key VARCHAR NOT NULL,
        squad_name VARCHAR NOT NULL,
        leader VARCHAR NOT NULL,
        finished_at DATETIME NOT NULL,
        PRIMARY KEY (thread_key)
        """,
    )
    _rebuild(
        conn,
        "peer_messages",
        "id, sender, recipient, text, reply_to, sender_label, created_at, "
        "delivered_at, squad_key, tell_on_stop, wake",
        """
        id VARCHAR NOT NULL,
        sender VARCHAR NOT NULL,
        recipient VARCHAR NOT NULL,
        text VARCHAR NOT NULL,
        reply_to VARCHAR,
        sender_label VARCHAR NOT NULL,
        created_at DATETIME NOT NULL,
        delivered_at DATETIME,
        squad_key VARCHAR,
        tell_on_stop BOOLEAN,
        wake BOOLEAN,
        PRIMARY KEY (id)
        """,
    )
    _rebuild(
        conn,
        "squad_direct_log",
        "id, message_id, sender, recipients, text, created_at, squad_key",
        """
        id INTEGER NOT NULL,
        message_id VARCHAR NOT NULL,
        sender VARCHAR NOT NULL,
        recipients JSON NOT NULL,
        text VARCHAR NOT NULL,
        created_at DATETIME NOT NULL,
        squad_key VARCHAR NOT NULL,
        PRIMARY KEY (id)
        """,
    )
    _rebuild(
        conn,
        "squad_posts",
        'id, "key", squad_id, author, label, text, created_at',
        """
        id INTEGER NOT NULL,
        "key" VARCHAR NOT NULL,
        squad_id INTEGER NOT NULL,
        author VARCHAR,
        label VARCHAR NOT NULL,
        text VARCHAR NOT NULL,
        created_at DATETIME NOT NULL,
        PRIMARY KEY (id),
        UNIQUE ("key"),
        FOREIGN KEY(squad_id) REFERENCES squads (id) ON DELETE CASCADE
        """,
    )
    _rebuild(
        conn,
        "squad_wakes",
        "post_id, thread_key, label, read_at",
        """
        post_id INTEGER NOT NULL,
        thread_key VARCHAR NOT NULL,
        label VARCHAR NOT NULL,
        read_at DATETIME,
        PRIMARY KEY (post_id, thread_key),
        FOREIGN KEY(post_id) REFERENCES squad_posts (id) ON DELETE CASCADE
        """,
    )
    for table, column in (
        ("peer_messages", "recipient"),
        ("squad_direct_log", "sender"),
        ("squad_direct_log", "squad_key"),
        ("squad_posts", "squad_id"),
        ("squad_wakes", "thread_key"),
    ):
        conn.exec_driver_sql(f"CREATE INDEX ix_{table}_{column} ON {table} ({column})")


def _to_datetime(conn: Connection, table: str, column: str) -> None:
    """Rewrite a column's epoch seconds as the UTC text a DATETIME column holds."""
    rows = conn.exec_driver_sql(
        f"SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL"
    ).all()
    written: list[tuple[str, int]] = []
    unreadable = 0
    for rowid, seconds in rows:
        try:
            moment = datetime.fromtimestamp(seconds, UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            # Never NULL, which would make a read message unread.
            moment = datetime.fromtimestamp(0, UTC)
            unreadable += 1
        stored = moment.replace(tzinfo=None).isoformat(" ", "microseconds")
        written.append((stored, rowid))
    if written:
        update = f"UPDATE {table} SET {column} = ? WHERE rowid = ?"
        conn.exec_driver_sql(update, written)
    log.info(
        "schema: %s.%s: converted %d times, replaced %d unreadable ones with 1970",
        table,
        column,
        len(written) - unreadable,
        unreadable,
    )


def _drop_unused(conn: Connection) -> None:
    """Drop the leftover columns this database has, logging how many held a value."""
    for table, column in _UNUSED:
        columns = conn.exec_driver_sql(f"PRAGMA table_info({table})")
        if column not in {name for _, name, *_ in columns}:
            continue
        query = f"SELECT count({column}) FROM {table}"
        held = conn.exec_driver_sql(query).scalar_one()
        conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        log.info(
            "schema: dropped %s.%s, which had a value in %d rows", table, column, held
        )


def _tidy_columns(conn: Connection) -> None:
    """Store every time as date and time text, and drop the columns nothing reads."""
    _declare_times(conn)
    for table, column in _EPOCHS:
        _to_datetime(conn, table, column)
    _drop_unused(conn)


#: ``(version, step)`` in order, numbered from 2: version 1 is ``baseline.sql``.
#: A released step is never changed. docs/OPERATIONS.md says how to add one.
STEPS: list[tuple[int, Callable[[Connection], None]]] = [
    (2, _enforce_squad_links),
    (3, _tidy_columns),
]
