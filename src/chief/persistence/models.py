"""SQLAlchemy schema. A change here needs a step in ``persistence/steps.py``."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Dialect,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    TypeDecorator,
    func,
    literal_column,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _in_squad() -> ForeignKey:
    return ForeignKey("squads.id", ondelete="CASCADE")


def _utcnow() -> datetime:
    return datetime.now(UTC)


# The sender of chief's own mail, and the label of words from a session.
CHIEF = "chief"
PEER = "peer"
# Between a stranger member and its call number: the sender of chief's notice of a
# call the gate held, which reads as the member's own mail but is not. A stop notice
# says "held call #N", so this must differ or the stop would count as already told.
GATED_CALL = " (gated call #"


def mail_author(sender: str) -> str:
    """Name the session a mail's sender is: a member's notice is ``member (reason)``."""
    return sender.partition(" (")[0]


class Base(DeclarativeBase):
    """Declarative base for all chief tables."""


class EpochTime(TypeDecorator[float]):
    """Epoch seconds in Python, stored as the UTC date and time other columns hold."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(
        self, value: float | None, dialect: Dialect
    ) -> datetime | None:
        """Turn seconds into the moment to store."""
        return None if value is None else datetime.fromtimestamp(value, UTC)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> float | None:
        """Turn the stored moment back into seconds."""
        # SQLite drops the zone; the column holds UTC.
        return None if value is None else value.replace(tzinfo=UTC).timestamp()


class _Stamped:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class SessionRow(_Stamped, Base):
    """One conversation thread and its per-thread settings."""

    __tablename__ = "sessions"

    thread_key: Mapped[str] = mapped_column(String, primary_key=True)
    channel: Mapped[str] = mapped_column(String)
    # Per-thread stream policy (StreamPolicy.to_dict); None = fall back to the
    # channel default. Nullable so _reconcile_columns adds it to legacy DBs.
    # Deferred: text that isn't JSON fails only its own read, not every load of
    # the row.
    stream_policy: Mapped[dict[str, object] | None] = mapped_column(
        JSON, default=None, deferred=True
    )
    # Idle compaction, all nullable so _reconcile_columns adds them: seconds the
    # thread may sit idle before it compacts (None = follow the global setting,
    # 0 = off), when its last turn ended, and whether that idle stretch has
    # already been dealt with (a turn clears it).
    idle_compact_s: Mapped[int | None] = mapped_column(Integer, default=None)
    last_turn_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    idle_compacted: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # The thread that speaks to the owner for this one; None = it does so itself.
    # Nullable for the same reason.
    proxy: Mapped[str | None] = mapped_column(String, default=None)
    # Guarded: not deleted, and cleared only by the owner. None = never set, which boot
    # fills in for the owner's own threads. Nullable for the same reason.
    shielded: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # The thread key of the agent that created this session. None = owner-made or
    # unknown, so its delete or clear always gets the owner's card. Nullable likewise.
    made_by: Mapped[str | None] = mapped_column(String, default=None)
    # Set once the owner has typed into this thread. None = not yet. Nullable likewise.
    owner_typed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # The owner-visible text of the error that ended the last turn; None = none.
    # Kept until the next turn or a clear, so a restart still shows it.
    error: Mapped[str | None] = mapped_column(String, default=None)
    # Verified: the owner vouches for it, so its messages to others are the lead's
    # (verifying also guards it). None = not verified. Nullable likewise.
    verified: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # How far the owner has read: messages newer than this are unread. None counts as
    # read (a chat from before the mark existed; start_read_marks sets it at boot).
    # Nullable for the same reason.
    read_to: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class MessageRow(_Stamped, Base):
    """One transcript entry, stored as the provider-seam wire dict."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_key: Mapped[str] = mapped_column(String, index=True)
    message: Mapped[dict[str, object]] = mapped_column(JSON)
    # Set when a shortening splits what the model and the page see. "page": folded
    # away, or the original of a message the model sees trimmed. "model": a copy the
    # model sees but the page does not. None: both see it. Nullable so
    # _reconcile_columns adds it to legacy DBs.
    only_for: Mapped[str | None] = mapped_column(String, default=None)


#: The ``only_for`` of a row the model does not read.
PAGE_ONLY = "page"
#: The rows the model reads. The value is written into the SQL, not bound: sqlite uses
#: the index below only for a query that has the index's own condition.
MODEL_VIEW = MessageRow.only_for.is_distinct_from(literal_column(f"'{PAGE_ONLY}'"))
#: Finds a chat's model rows without passing its older ones, which only pile up.
MODEL_VIEW_INDEX = Index(
    "ix_messages_model_view", MessageRow.thread_key, sqlite_where=MODEL_VIEW
)


class DirectRow(Base):
    """The owner's log of one send: every copy's recipients, kept past a clear."""

    __tablename__ = "squad_direct_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # The send's shared id, which every copy's id starts with.
    message_id: Mapped[str] = mapped_column(String)
    sender: Mapped[str] = mapped_column(String, index=True)
    # {"to": [...], "cc": [...], "bcc": [...]}, as the send named them.
    recipients: Mapped[dict[str, list[str]]] = mapped_column(JSON)
    text: Mapped[str] = mapped_column(String)
    created_at: Mapped[float] = mapped_column(EpochTime)
    # One row per squad a sender or recipient belongs to; a squad's delete drops its
    # rows.
    squad_key: Mapped[str] = mapped_column(String, index=True)


class PeerMessageRow(Base):
    """A message to a session from another session or one of its subagents."""

    __tablename__ = "peer_messages"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # A session's thread key or a subagent's run id. A stop notice from a squad
    # member carries the member's key, plus " (<reason>)" while work is open.
    sender: Mapped[str] = mapped_column(String)
    recipient: Mapped[str] = mapped_column(String, index=True)
    # Rendered with its header, exactly as the recipient reads it.
    text: Mapped[str] = mapped_column(String)
    reply_to: Mapped[str | None] = mapped_column(String, default=None)
    # Who the transcript says it is from (``provider.base.SENDER_KEY``).
    sender_label: Mapped[str] = mapped_column(String)
    # Epoch seconds, as arrival stamps take them.
    created_at: Mapped[float] = mapped_column(EpochTime)
    # None until the message is in the recipient's transcript.
    delivered_at: Mapped[float | None] = mapped_column(EpochTime, default=None)
    # The key of the squad whose member's stop or finish this tells of, else None.
    # Nullable so _reconcile_columns adds it.
    squad_key: Mapped[str | None] = mapped_column(String, default=None)
    # Set on a message asking to be told once when its recipient next stops; the
    # notice clears it. Nullable so _reconcile_columns adds it.
    tell_on_stop: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # False on a note for a squad leader: read at its next turn, but it starts no
    # turn and is no unread mail for a wake. None (the default) means wake, as
    # ever. Nullable so _reconcile_columns adds it.
    wake: Mapped[bool | None] = mapped_column(Boolean, default=None)


class SquadRow(_Stamped, Base):
    """A team of sessions led by one session, which is not one of its members."""

    __tablename__ = "squads"
    # An id is never reused: a squad's key and rows that outlive it name it by id.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True)
    leader: Mapped[str] = mapped_column(String, unique=True)
    # Whether the leader's session was created for this squad.
    leader_made: Mapped[bool] = mapped_column(Boolean, default=False)
    # Nullable so an older database gets the column from _reconcile_columns.
    stopped: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Nullable so _reconcile_columns adds them: the git repo the squad works on,
    # and the owner's note on how its work lands.
    repo: Mapped[str | None] = mapped_column(String, default=None)
    landing: Mapped[str | None] = mapped_column(String, default=None)
    # Dollars the squad's members may spend before it stops; None is no limit.
    limit_usd: Mapped[float | None] = mapped_column(Float, default=None)
    # The chat or leader whose auto-mode setting the squad was made with.
    # Kept because the squad's auto mode is settled only after this row is saved. If
    # chief stops in between, or that read fails, this is all that tells the package
    # on a later read to start the squad off, not on the default or a changed pin.
    origin: Mapped[str | None] = mapped_column(String, default=None)
    # Nullable so _reconcile_columns adds it: False closes the members' talk to each
    # other and to the group chat; NULL or True is the default, talk on.
    members_talk: Mapped[bool | None] = mapped_column(Boolean, default=None)
    # The permission group names a new member starts with. Nullable so
    # _reconcile_columns adds it; NULL and [] both mean none.
    permission_groups: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), default=None
    )
    # The last group chat post the owner has read. NULL is a squad from before the
    # mark existed; start_read_marks sets it at boot.
    owner_read: Mapped[int | None] = mapped_column(Integer, default=0)


class SquadMemberRow(_Stamped, Base):
    """A session's place in a squad; the primary key allows it only one."""

    __tablename__ = "squad_members"

    thread_key: Mapped[str] = mapped_column(String, primary_key=True)
    squad_id: Mapped[int] = mapped_column(Integer, _in_squad(), index=True)
    # Whether the session was created for this squad.
    made: Mapped[bool] = mapped_column(Boolean, default=False)
    # Whether it does one job, then finishes. Nullable so _reconcile_columns adds it.
    temporary: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Where the owner put it among the members, counted from 0. None, as in an older
    # database, is after every placed one, in join order.
    place: Mapped[int | None] = mapped_column(Integer, default=None)


class SidebarPlaceRow(Base):
    """Where the owner put a chat or a squad in the sidebar's own order."""

    __tablename__ = "sidebar_places"

    # A thread key, or a ``Squad.key``.
    key: Mapped[str] = mapped_column(String, primary_key=True)
    place: Mapped[int] = mapped_column(Integer)


class FinishedSessionRow(Base):
    """A temporary session that has finished: read only, until it is deleted."""

    __tablename__ = "finished_sessions"

    thread_key: Mapped[str] = mapped_column(String, primary_key=True)
    # Copied from its squad, which may be deleted before the session is.
    squad_key: Mapped[str] = mapped_column(String)
    squad_name: Mapped[str] = mapped_column(String)
    leader: Mapped[str] = mapped_column(String)
    finished_at: Mapped[float] = mapped_column(EpochTime)


class OpenCardRow(Base):
    """An approval card the owner has not answered, kept across a restart."""

    __tablename__ = "open_cards"
    # A number is never reused, even after its row is deleted.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_key: Mapped[str] = mapped_column(String)
    # The call the card asks about, as a restart's notice names it.
    call: Mapped[str] = mapped_column(String)
    held: Mapped[bool] = mapped_column(Boolean, default=False)
    # The owner's verdict once given ("once", "always", "deny"); None until then.
    answer: Mapped[str | None] = mapped_column(String, default=None)


class SquadPostRow(Base):
    """One post in a squad's group chat."""

    __tablename__ = "squad_posts"

    # Counts up, so it orders the board and marks how far each reader got.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # The id sessions see; it shares ``PeerMessageRow.id``'s place in transcripts.
    key: Mapped[str] = mapped_column(String, unique=True)
    squad_id: Mapped[int] = mapped_column(Integer, _in_squad(), index=True)
    # The posting thread; None for the owner, whom no thread key may spell.
    author: Mapped[str | None] = mapped_column(String, default=None)
    # Who a reader's transcript says it is from, unless a wake says otherwise.
    label: Mapped[str] = mapped_column(String)
    # Rendered with its header, exactly as every reader reads it.
    text: Mapped[str] = mapped_column(String)
    created_at: Mapped[float] = mapped_column(EpochTime)


class SquadTaskRow(Base):
    """One task on a squad's task board, numbered within its squad."""

    __tablename__ = "squad_tasks"

    squad_id: Mapped[int] = mapped_column(Integer, _in_squad(), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String)
    result: Mapped[str] = mapped_column(String, default="")
    depends_on: Mapped[list[int]] = mapped_column(JSON, default=list)
    assignees: Mapped[list[str]] = mapped_column(JSON, default=list)
    # Whether the owner or leader was already reminded that nothing is moving.
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    # The branches its assignees worked on, kept once it is done. Nullable so an
    # older database gains the column in place (db._reconcile_columns).
    branches: Mapped[list[str] | None] = mapped_column(JSON, default=None)
    # Each note's author, time and text, oldest first; nullable like ``branches``.
    notes: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)


class SquadWakeRow(Base):
    """A thread a post wakes, and who the post is from to that thread."""

    __tablename__ = "squad_wakes"

    post_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("squad_posts.id", ondelete="CASCADE"), primary_key=True
    )
    thread_key: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    label: Mapped[str] = mapped_column(String)
    # When the thread read the post; None until then.
    read_at: Mapped[float | None] = mapped_column(EpochTime, default=None)


class SquadReaderRow(Base):
    """How far a leader or member has read its squad's board."""

    __tablename__ = "squad_readers"

    thread_key: Mapped[str] = mapped_column(String, primary_key=True)
    squad_id: Mapped[int] = mapped_column(Integer, _in_squad(), index=True)
    # The last post read; 0 when there is none.
    read: Mapped[int] = mapped_column(Integer)


class SquadWorktreeRow(_Stamped, Base):
    """A git worktree made for a squad's session, until it is settled."""

    __tablename__ = "squad_worktrees"

    # ``Squad.key``; in the primary key, as a session may join a squad before its
    # last one is done with it.
    squad_key: Mapped[str] = mapped_column(String, primary_key=True)
    thread_key: Mapped[str] = mapped_column(String, primary_key=True)
    # Who hears what became of it; the squad may be gone by then.
    leader: Mapped[str] = mapped_column(String)
    repo: Mapped[str] = mapped_column(String)
    path: Mapped[str] = mapped_column(String)
    branch: Mapped[str] = mapped_column(String)


class MonitorRow(_Stamped, Base):
    """An agent-created event subscription that wakes a thread when it fires."""

    __tablename__ = "monitors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str] = mapped_column(String)
    watch_channel: Mapped[str] = mapped_column(String)
    wake_channel: Mapped[str] = mapped_column(String)
    wake_thread: Mapped[str] = mapped_column(String)
    predicate: Mapped[dict[str, object]] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class ScheduleRow(_Stamped, Base):
    """A schedule that wakes a thread with a prompt, or runs a shell command."""

    __tablename__ = "schedules"
    # A number is never reused: a firing or a card may still name a deleted one.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str] = mapped_column(String)
    spec: Mapped[str] = mapped_column(String)
    wake_channel: Mapped[str] = mapped_column(String)
    wake_thread: Mapped[str] = mapped_column(String)
    prompt: Mapped[str] = mapped_column(String, default="")
    # Exactly one of prompt/command is set: a command row fires unattended on
    # its own shell and never wakes the agent, so it carries no prompt. A wake
    # holds None; rows stored as "" before create wrote None count as wakes too.
    command: Mapped[str | None] = mapped_column(String, default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # A fresh prompt schedule wipes its target session's transcript right
    # before each fire, so every run starts clean (a daily brief). Nullable so
    # the additive column reconcile can add it to an existing database.
    fresh: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # The thread that made it, so that thread is told when it ends. Nullable so
    # the column reconcile adds it to an existing database; old rows have none.
    made_by: Mapped[str | None] = mapped_column(String, default=None)
    # A command the owner kept when its chat was deleted: it runs on with no chat.
    # Nullable so the column reconcile adds it to an existing database.
    kept: Mapped[bool | None] = mapped_column(Boolean, default=None)


# Matches the schedules that hold no command, whether stored as None or "".
NO_COMMAND = func.coalesce(ScheduleRow.command, "") == ""


WakeRow = MonitorRow | ScheduleRow

# What such a row held when the owner was shown it (``stored_words``).
Stored = Mapping[str, object]


def stored_words(row: WakeRow) -> Stored:
    """Say what a schedule or monitor does now, for the owner's card on moving it.

    Args:
        row: The row as stored.
    """
    shared: Stored = {"wakes": row.wake_thread, "description": row.description}
    if isinstance(row, ScheduleRow):
        own = {"spec": row.spec, "prompt": row.prompt, "fresh": bool(row.fresh)}
        return {**shared, **own}
    return {**shared, "watches": row.watch_channel, "predicate": row.predicate}


class SpendRow(_Stamped, Base):
    """One model call's dollar cost, for the per-cycle budget."""

    __tablename__ = "spend"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_key: Mapped[str] = mapped_column(String)
    cost: Mapped[float] = mapped_column(Float)
    # The squad's key the cost is charged to, its ``outside_key`` for a chat with
    # others, or None. Nullable so the column reconcile adds it to an existing
    # database.
    squad: Mapped[str | None] = mapped_column(String, default=None)


class StrangerRow(_Stamped, Base):
    """Metadata-only record of a message from an unknown sender (no content)."""

    __tablename__ = "strangers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String)
    sender: Mapped[str] = mapped_column(String)
    thread_key: Mapped[str] = mapped_column(String)
