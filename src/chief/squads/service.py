"""The squad rules: who may lead or join, and what happens when someone goes.

Every caller (``/squad``, and later tools and the web page) changes squads
through :class:`SquadService`, and every route that deletes a session passes
:meth:`SquadService.deleting`, so a squad with members always has a leader.
"""

from collections.abc import Awaitable, Callable

from chief.agent.manager import SessionManager
from chief.card_surface import Tell
from chief.persistence.squads import Squad, SquadStore
from chief.policy import Audience
from chief.squads.changes import ChangeLock
from chief.squads.proxies import SquadProxies
from chief.squads.roster import check_free, find, free_name, key_in, made_by
from chief.squads.seats import Deletion, LeaderChange, Seat, Seats
from chief.squads.text import (
    SquadError,
    SquadFullError,
    leader_choices,
    short_name,
    summary,
)


class SquadService(SquadProxies):
    """Owns squad membership and proxies; changes run one at a time."""

    def __init__(
        self,
        store: SquadStore,
        manager: SessionManager,
        audience: Audience,
        primary: str,
        model_aliases: frozenset[str],
        tell: Tell,
        tell_owner: Callable[[str], Awaitable[None]],
        on_change: Callable[[], Awaitable[None]],
    ) -> None:
        """Wire the service; attach it with ``SessionManager.set_squads``.

        Args:
            store: Holds the squads.
            manager: Finds, creates and deletes sessions.
            audience: Tells whether a thread's surface reaches only the owner.
            primary: The owner's primary thread, which may lead but not join;
                the default proxy.
            model_aliases: Model aliases a created session may use.
            tell: Delivers a new leader's first message.
            tell_owner: Tells the owner that sessions lost their proxy.
            on_change: Called after each change is stored, with the lock free.
        """
        # Held across every check and its write. Never call ``manager.delete``
        # under it: that takes it again, through ``deleting``.
        self._lock = ChangeLock(on_change)
        seats = Seats(manager, audience, primary, model_aliases, store.proxies)
        super().__init__(store, self._lock, manager, seats, primary, tell_owner)
        self._tell = tell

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

        Returns:
            The new squad.

        Raises:
            SquadError: If a name, the leader or the member is refused; nothing
                is written then.
        """
        async with self._lock:
            squads = await self._store.all()
            name = free_name(squads, name)
            if leader is None:
                seat = await self._seats.fresh(f"{name}-lead")
            else:
                seat = await self._seats.find(leader, model, effort, channel)
            check_free(squads, seat.thread_key)
            self._seats.check_leader(seat)
            joining = (
                None
                if member is None
                else await self._seats.joining(squads, member, leader=seat.thread_key)
            )
            await self._seats.fill(seat, model, effort)
            if joining is not None:
                await self._seats.fill(joining, None, None)
            if proxy is not None:
                through = Seat(*proxy, created=False)
                proxies = await self._store.proxies()
                key = seat.thread_key
                if self._proxy_problem(key, through, squads, proxies) is None:
                    await self._store_proxy(seat, through)
            joined = None if joining is None else (joining.thread_key, joining.made)
            return await self._store.insert(name, seat.thread_key, seat.made, joined)

    async def add(
        self,
        squad: str,
        who: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        limit: int | None = None,
    ) -> Seat:
        """Add a session to a squad, creating it if it doesn't exist.

        Args:
            squad: The squad's name.
            who: The session's name or thread key.
            model: A created session's model.
            effort: A created session's reasoning effort.
            limit: Most members the squad may have; None means no limit.

        Returns:
            The session that joined.

        Raises:
            SquadFullError: If the squad already has ``limit`` members.
            SquadError: If there is no such squad or the session can't join.
        """
        async with self._lock:
            squads = await self._store.all()
            found = find(squads, squad)
            seat = await self._seats.joining(squads, who, model, effort)
            if limit is not None and len(found.members) >= limit:
                raise SquadFullError(
                    f"squad {found.name} is full: it has {limit} members"
                )
            await self._seats.fill(seat, model, effort)
            await self._store.add_member(found.id, seat.thread_key, seat.made)
            return seat

    async def remove(self, squad: str, who: str) -> bool:
        """Take a session out of a squad; the session itself stays.

        Args:
            squad: The squad's name.
            who: The session's name or thread key.

        Returns:
            Whether that deleted the squad, as it left no members.

        Raises:
            SquadError: If it isn't in the squad, or leads one with members.
        """
        async with self._lock:
            found = find(await self._store.all(), squad)
            key = key_in(found, who)
            if key == found.leader and found.members:
                raise SquadError(
                    f"can't remove {short_name(key)}: {leader_choices(found)}"
                )
            await self._store.remove(key)
            return not set(found.members) - {key}

    async def rename(self, squad: str, name: str) -> str:
        """Rename a squad.

        Args:
            squad: Its name now.
            name: Its new name.

        Returns:
            The name as stored.

        Raises:
            SquadError: If there is no such squad or the new name can't be used.
        """
        async with self._lock:
            squads = await self._store.all()
            found = find(squads, squad)
            name = free_name([s for s in squads if s.id != found.id], name)
            await self._store.rename(found.id, name)
            return name

    async def set_leader(
        self,
        squad: str,
        who: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        leaving: bool = False,
    ) -> LeaderChange:
        """Give a squad a new leader and tell it what it now leads.

        The old leader stays as a member if it may be one, else it leaves. With
        ``leaving`` it always leaves, and the squad may be left with no members.

        Args:
            squad: The squad's name.
            who: A member, a session in no squad, or a name to create one with.
            model: A created leader's model.
            effort: A created leader's reasoning effort.
            leaving: The old leader goes whether or not it may be a member.

        Returns:
            Who leads now and what became of the old leader.

        Raises:
            SquadError: If it can't lead the squad, or no member would be left.
        """
        async with self._lock:
            squads = await self._store.all()
            found = find(squads, squad)
            seat = await self._seats.find(who, model, effort)
            key, old = seat.thread_key, found.leader
            if key == old:
                raise SquadError(f"{short_name(key)} already leads squad {found.name}")
            check_free([s for s in squads if s.id != found.id], key)
            self._seats.check_leader(seat)
            old_channel = await self._manager.channel(old) or ""
            problem = await self._seats.member_problem(old, old_channel)
            stays = not leaving and problem is None
            emptied = found.members and not stays and not set(found.members) - {key}
            if emptied and not leaving:
                raise SquadError(
                    f"squad {found.name} would have no members left, because "
                    f"{short_name(old)} can lead but not be a member; add another "
                    "session first, or delete the squad"
                )
            await self._seats.fill(seat, model, effort)
            made = found.members.get(key, seat.made)
            await self._store.set_leader(found, key, made, demote=stays)
            changed = find(await self._store.all(), found.name)
        await self._tell(seat.channel, key, summary(changed, old))
        return LeaderChange(seat, old, stays)

    async def delete(
        self, squad: str, *, sessions: bool = False, keep: str | None = None
    ) -> Deletion:
        """Delete a squad; its sessions stay unless asked otherwise.

        Args:
            squad: The squad's name.
            sessions: Also delete the sessions in it that were created for it.
            keep: A session to leave alone even if it was created for the squad.

        Returns:
            Which sessions went, and which could not be deleted.

        Raises:
            SquadError: If there is no such squad, or a session to delete is
                mid-turn; nothing is deleted then.
        """
        async with self._lock:
            found = find(await self._store.all(), squad)
            made = [key for key in made_by(found) if sessions and key != keep]
            if busy := [short_name(key) for key in made if self._seats.busy(key)]:
                raise SquadError(
                    f"{', '.join(busy)} still working; try again once idle"
                )
            await self._store.delete(found.id)
        result = Deletion([], [])
        for key in made:
            (result.sessions if await self._seats.discard(key) else result.kept).append(
                key
            )
        return result

    def check_leader(self, thread_key: str, channel: str) -> None:
        """Refuse a thread that can't lead a squad.

        Args:
            thread_key: The thread.
            channel: Its channel.

        Raises:
            SquadError: If it is not an owner-only web or iMessage thread.
        """
        self._seats.check_leader(Seat(thread_key, channel, False))
