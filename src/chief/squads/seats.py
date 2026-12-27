"""Which sessions may lead or join a squad, and creating one that is missing."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from chief.agent.manager import SessionManager
from chief.agent.seeding import create_seeded
from chief.agent.silent_tool import IMESSAGE_CHANNEL
from chief.agent.squad_link import DeleteRefusedError
from chief.persistence.squads import Squad
from chief.policy import Audience
from chief.provider.model_names import UnknownModelError
from chief.squads.roster import check_free
from chief.squads.text import WEB_PREFIX, SquadError, clean_name, short_name

WEB_CHANNEL = "web"
LEADER_CHANNELS = (WEB_CHANNEL, IMESSAGE_CHANNEL)
# The web page's permanent chat: made on demand, but never disposable.
_WEB_MAIN = "web:main"

# (channel, thread): run the turn a session's transcript still owes.
Wake = Callable[[str, str], None]


async def wake_held(
    manager: SessionManager, wake: Wake, threads: Iterable[str]
) -> None:
    """Wake sessions a stopped squad no longer holds, skipping any that is gone.

    Args:
        manager: Finds each session's channel.
        wake: Runs a session's held input.
        threads: The sessions' thread keys.
    """
    for thread_key in threads:
        channel = await manager.channel(thread_key)
        if channel is not None:
            wake(channel, thread_key)


@dataclass(frozen=True)
class Seat:
    """A session given a role, and whether it was created for it."""

    thread_key: str
    channel: str
    created: bool

    @property
    def made(self) -> bool:
        """Whether the squad may delete the session along with itself."""
        return self.created and self.thread_key != _WEB_MAIN


@dataclass(frozen=True)
class LeaderChange:
    """A new leader, and whether the old one stayed on as a member."""

    seat: Seat
    old_leader: str
    old_leader_stays: bool


@dataclass(frozen=True)
class Deletion:
    """The sessions deleted with a squad, and any that could not be."""

    sessions: list[str]
    kept: list[str]


class Seats:
    """Resolves and deletes the sessions squad changes name; holds no state."""

    def __init__(
        self,
        manager: SessionManager,
        audience: Audience,
        primary: str,
        model_aliases: frozenset[str],
        wake: Wake,
    ) -> None:
        """Bind to the sessions.

        Args:
            manager: Finds and creates sessions.
            audience: Tells whether a thread's surface reaches only the owner.
            primary: The owner's primary thread, which may lead but not join.
            model_aliases: Model aliases a created session may use.
            wake: Runs the held input of a session leaving a stopped squad.
        """
        self._manager = manager
        self._audience = audience
        self._primary = primary
        self._aliases = model_aliases
        self._wake = wake

    async def find(
        self,
        who: str,
        model: str | None,
        effort: str | None,
        channel: str | None = None,
    ) -> Seat:
        """Find the named session, or plan a new web one; nothing is written.

        Args:
            who: The session's name or thread key.
            model: The model asked for, which only a new session may be given.
            effort: The effort asked for, likewise.
            channel: The channel ``who`` is known to have, with or without a row.

        Returns:
            The session's seat, ``created`` when it is yet to be made.

        Raises:
            SquadError: If an existing session is given a model or effort, or
                a new one can't have that name.
        """
        for key in (who, WEB_PREFIX + who):
            if (known := await self._manager.channel(key) or channel) is None:
                continue
            if model is not None or effort is not None:
                raise SquadError(
                    f"{short_name(key)} already exists; a model or effort is only "
                    "for a new session (use /model or /effort in it)"
                )
            return Seat(key, known, created=False)
        name = clean_name(short_name(who))
        return Seat(WEB_PREFIX + name, WEB_CHANNEL, created=True)

    async def fresh(self, base: str) -> Seat:
        """Plan a new web session under the first name nothing has yet.

        Args:
            base: The name to try first; ``-2``, ``-3``, ... follow it.

        Returns:
            A seat for a session that does not exist yet.

        Raises:
            SquadError: If a name can't be used.
        """
        name, number = clean_name(base), 1
        candidate = name
        while await self._taken(candidate):
            number += 1
            candidate = clean_name(f"{name}-{number}")
        return Seat(WEB_PREFIX + candidate, WEB_CHANNEL, created=True)

    async def _taken(self, name: str) -> bool:
        for key in (name, WEB_PREFIX + name):
            if await self._manager.channel(key) is not None:
                return True
        return False

    async def fill(self, seat: Seat, model: str | None, effort: str | None) -> None:
        """Make sure a seat's session exists, once every check has passed.

        Args:
            seat: The seat from :meth:`find`.
            model: A new session's model.
            effort: A new session's reasoning effort.

        Raises:
            SquadError: If the model is unknown or the name was just taken.
        """
        try:
            created = await create_seeded(
                self._manager,
                self._aliases,
                seat.thread_key,
                seat.channel,
                model=model,
                effort=effort,
            )
        except UnknownModelError as error:
            raise SquadError(str(error)) from error
        if seat.created and not created:
            raise SquadError(f"{short_name(seat.thread_key)} just appeared; try again")

    async def delete(self, threads: Iterable[str]) -> Deletion:
        """Delete sessions a squad made, except any that has become a leader.

        Args:
            threads: The sessions' thread keys.

        Returns:
            Which sessions went, and which could not be deleted.
        """
        result = Deletion([], [])
        for thread_key in threads:
            try:
                gone = await self._manager.delete(thread_key)
            except DeleteRefusedError:  # it began leading another squad just now
                gone = False
            (result.sessions if gone else result.kept).append(thread_key)
        return result

    async def wake(self, threads: Iterable[str]) -> None:
        """Wake sessions that left a stopped squad (see :func:`wake_held`).

        Args:
            threads: The sessions' thread keys.
        """
        await wake_held(self._manager, self._wake, threads)

    def busy(self, thread_key: str) -> bool:
        """Whether a session is mid-turn.

        Args:
            thread_key: The session.
        """
        session = self._manager.peek(thread_key)
        return session is not None and session.busy

    def check_leader(self, seat: Seat) -> None:
        """Refuse a session that can't lead a squad.

        Args:
            seat: The session.

        Raises:
            SquadError: If it is not an owner-only web or iMessage thread.
        """
        if seat.channel not in LEADER_CHANNELS or not self._audience(
            seat.channel, seat.thread_key
        ):
            raise SquadError(
                f"{seat.thread_key} can't lead a squad: a leader is a web chat or "
                "your own iMessage thread"
            )

    async def joining(
        self,
        squads: Sequence[Squad],
        who: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        leader: str | None = None,
    ) -> Seat:
        """Find a session that is to join a squad, or refuse it.

        Args:
            squads: Every squad; the session may be in none of them.
            who: The session's name or thread key.
            model: The model asked for, which only a new session may be given.
            effort: The effort asked for, likewise.
            leader: The squad's leader, which may not also join it.

        Returns:
            The session's seat; nothing is written.

        Raises:
            SquadError: If the session can't join, or it is ``leader``.
        """
        seat = await self.find(who, model, effort)
        check_free(squads, seat.thread_key)
        if (problem := self.member_problem(seat.thread_key, seat.channel)) is not None:
            raise SquadError(problem)
        if seat.thread_key == leader:
            raise SquadError(f"{short_name(leader)} can't join the squad it leads")
        return seat

    def member_problem(self, thread_key: str, channel: str) -> str | None:
        """Say why a thread can't be a member; None when it can.

        Args:
            thread_key: The thread.
            channel: Its channel.
        """
        if thread_key == self._primary:
            return (
                f"{short_name(thread_key)} is your main chat: it can lead a squad "
                "but can't be a member"
            )
        if channel != WEB_CHANNEL:
            return f"{thread_key} can't be a member: only web chats can"
        return None
