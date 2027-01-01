"""Creating a squad, and adding sessions to one."""

from collections.abc import Awaitable, Callable, Collection

from chief.persistence.squads import Squad
from chief.squads.proxies import SquadProxies
from chief.squads.roster import check_free, find, free_name
from chief.squads.seats import Seat
from chief.squads.shared import make_shared_dir
from chief.squads.text import (
    KeepsCardsError,
    OutsideError,
    SquadError,
    SquadFullError,
    short_name,
)


class SquadCreation(SquadProxies):
    """Creates and fills squads, under the lock squad changes hold."""

    async def create(
        self,
        name: str | None,
        leader: str | None,
        *,
        channel: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        member: str | None = None,
        proxy: tuple[str, str] | None = None,
        origin: str | None = None,
    ) -> Squad:
        """Create a squad, optionally with one member.

        Args:
            name: Its name; None generates one.
            leader: The session to lead it; one that doesn't exist is created.
                None makes a new web session named ``<name>-lead``.
            channel: Set when ``leader`` is the calling thread's own key: its
                channel, used if the thread has no session row yet.
            model: A created leader's model.
            effort: A created leader's reasoning effort.
            member: A session to join it, created if it doesn't exist.
            proxy: The thread, as (thread key, channel), to speak to the owner
                for the leader; ignored if it may not be a proxy.
            origin: The thread whose auto-mode setting the squad starts on; None
                means its leader's.

        Returns:
            The new squad.

        Raises:
            SquadError: If a name, the leader or the member is refused; nothing
                is written then, but a leader this call made stays and is named.
        """
        async with self._held:
            squads = await self._store.all()
            name = free_name(squads, name)
            if leader is None:
                seat = await self._seats.fresh(f"{name}-lead")
            else:
                seat = await self._seats.find(leader, model, effort, channel)
            check_free(squads, seat.thread_key)
            self._seats.check_leader(seat)
            # A new squad talks, so a chat with others may not join it yet.
            joining = (
                None
                if member is None
                else await self._seats.joining(
                    squads, member, talks=True, leader=seat.thread_key
                )
            )
            await self._seats.fill(seat, model, effort, origin)
            if joining is not None:
                try:
                    await self._seats.fill(joining, None, None, origin)
                except SquadError as error:
                    if not seat.created:
                        raise
                    raise SquadError(
                        f"{error}; {short_name(seat.thread_key)} was made and stays, "
                        "and no squad was created"
                    ) from error
            if proxy is not None:
                through = Seat(*proxy, created=False)
                proxies = await self._store.proxies()
                key = seat.thread_key
                if self._proxy_problem(key, through, squads, proxies) is None:
                    await self._store_proxy(seat, through)
            joined = None if joining is None else (joining.thread_key, joining.made)
            squad = await self._store.insert(
                name, seat.thread_key, seat.made, joined, origin or seat.thread_key
            )
        make_shared_dir(squad.key)
        return squad

    async def check_joining(self, squad: str, thread_key: str, channel: str) -> Squad:
        """Say whether a session could join a squad, which :meth:`add` then does.

        Args:
            squad: The squad's name.
            thread_key: The session, which need not exist yet.
            channel: Its channel.

        Returns:
            The squad it would join; nothing is written.

        Raises:
            SquadError: If there is no such squad, or the session can't join.
        """
        async with self.holding() as squads:
            found = find(squads, squad)
            await self._seats.joining(
                squads,
                thread_key,
                talks=found.members_talk,
                channel=channel,
                into=found,
            )
            return found

    async def add(
        self,
        squad: str,
        who: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        limit: int | None = None,
        temporary: bool = False,
        ask_first: Callable[[str], Awaitable[bool]] | None = None,
        approved: Squad | None = None,
        origin: str | None = None,
        allowed_wider: Collection[str] | None = None,
    ) -> Seat:
        """Add a session to a squad, creating it if it doesn't exist.

        Args:
            squad: The squad's name.
            who: The session's name or thread key.
            model: A created session's model.
            effort: A created session's reasoning effort.
            limit: Most members the squad may have; None means no limit.
            temporary: Whether it does one job, then finishes; it must be new.
            ask_first: Whether the owner must approve an existing session's
                joining, by its thread key; one whose chat has others in it always
                needs it. None when the owner need not approve, or has.
            approved: The squad as the owner's card showed it, if there was one.
            origin: The agent thread adding it, if an agent is; a session it creates
                records that agent as its maker.
            allowed_wider: For an existing session: what the owner let it have past
                the squad's starting permission groups. None when not held to them.

        Returns:
            The session that joined.

        Raises:
            OutsideError: If others are in the session's chat, unless ``ask_first``
                is None.
            KeepsCardsError: If ``ask_first`` says so of the session.
            WiderError: If it has more than ``allowed_wider`` past those groups.
            SquadFullError: If the squad already has ``limit`` members.
            SquadError: If there is no such squad, it is not as approved, or the
                session can't join.
        """
        async with self.changing(squad, approved) as (squads, found):
            seat = await self._seats.joining(
                squads, who, model, effort, talks=found.members_talk, into=found
            )
            if seat.created:
                self._seats.check_groups(found, origin)
            if temporary and not seat.created:
                raise SquadError(
                    f"{short_name(seat.thread_key)} already exists; only a new "
                    "session can be temporary"
                )
            if ask_first and not seat.created:
                # First: such a chat keeps its own auto mode setting in a squad.
                if await self.outside(seat.thread_key):
                    raise OutsideError(seat.thread_key)
                if await ask_first(seat.thread_key):
                    raise KeepsCardsError(seat.thread_key)
            if allowed_wider is not None and not seat.created:
                await self._seats.check_wider(found, seat.thread_key, allowed_wider)
            if limit is not None and len(found.members) >= limit:
                raise SquadFullError(
                    f"squad {found.name} is full: it has {limit} members"
                )
            groups = found.permission_groups if seat.created else ()
            await self._seats.fill(seat, model, effort, origin, groups)
            await self._store.add_member(
                found.id, seat.thread_key, seat.made, temporary
            )
            return seat
