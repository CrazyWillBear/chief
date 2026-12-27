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
from chief.squads.creation import SquadCreation
from chief.squads.roster import check_free, find, free_name, key_in, made_by
from chief.squads.seats import WEB_CHANNEL, Deletion, LeaderChange, Seat, Seats
from chief.squads.text import (
    SquadError,
    SquadFullError,
    leader_choices,
    short_name,
    summary,
)
from chief.squads.wake import Wake
from chief.squads.worktrees import Worktrees, landing_note


class SquadService(SquadCreation):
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
        on_change: Callable[[set[str]], Awaitable[None]],
        wake: Wake,
        worktrees: Worktrees,
    ) -> None:
        """Wire the service; attach it with ``SessionManager.set_squads``.

        Args:
            store: Holds the squads.
            manager: Finds, creates and deletes sessions.
            audience: Tells whether a thread's surface reaches only the owner.
            primary: The owner's primary thread, which may lead but not join;
                the default proxy.
            model_aliases: Model aliases a created session may use.
            tell: Delivers chief's own mail: a new session's first message.
            tell_owner: Tells the owner that sessions lost their proxy.
            wake: Runs the held input of a session leaving a stopped squad.
            on_change: Called after each change is stored, with the lock free and
                the keys of the squads that were changed.
            worktrees: Vets a squad's repo; its ``sync`` belongs in ``on_change``.
        """
        # Held across every check and its write. Never call ``manager.delete``
        # under it: that takes it again, through ``deleting``.
        self._lock = ChangeLock(on_change)
        seats = Seats(
            manager,
            audience,
            primary,
            model_aliases,
            wake,
            store.proxies,
            self.finished,
        )
        super().__init__(store, self._lock, manager, seats, primary, tell_owner)
        self._tell = tell
        self._primary = primary
        self._worktrees = worktrees

    async def add(
        self,
        squad: str,
        who: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        limit: int | None = None,
        temporary: bool = False,
    ) -> Seat:
        """Add a session to a squad, creating it if it doesn't exist.

        Args:
            squad: The squad's name.
            who: The session's name or thread key.
            model: A created session's model.
            effort: A created session's reasoning effort.
            limit: Most members the squad may have; None means no limit.
            temporary: Whether it does one job, then finishes; it must be new.

        Returns:
            The session that joined.

        Raises:
            SquadFullError: If the squad already has ``limit`` members.
            SquadError: If there is no such squad or the session can't join.
        """
        async with self.changing(squad) as (squads, found):
            seat = await self._seats.joining(squads, who, model, effort)
            if limit is not None and len(found.members) >= limit:
                raise SquadFullError(
                    f"squad {found.name} is full: it has {limit} members"
                )
            if temporary and not seat.created:
                raise SquadError(
                    f"{short_name(seat.thread_key)} already exists; only a new "
                    "session can be temporary"
                )
            await self._seats.fill(seat, model, effort)
            await self._store.add_member(
                found.id, seat.thread_key, seat.made, temporary
            )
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
        async with self.changing(squad) as (_, found):
            key = key_in(found, who)
            if key == found.leader and found.members:
                raise SquadError(
                    f"can't remove {short_name(key)}: {leader_choices(found)}"
                )
            await self._store.remove(key)
        if found.stopped and key in found.members:
            await self._seats.wake([key])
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
        async with self.changing(squad) as (squads, found):
            name = free_name([s for s in squads if s.id != found.id], name)
            await self._store.rename(found.id, name)
            return name

    async def set_repo(
        self, squad: str, path: str | None, landing: str | None
    ) -> Squad:
        """Set a squad's repo, its note on how work lands, or both.

        Args:
            squad: The squad's name.
            path: A folder in the repo; None keeps the one it has.
            landing: The note; None keeps the one it has.

        Returns:
            The squad, once each session's worktree is made or has failed.

        Raises:
            SquadError: If the repo can't be used, or a note comes with none.
        """
        # Before the lock: git can hang, and other squads must not wait.
        checked = await self._worktrees.check(path) if path else None
        async with self.changing(squad) as (_, found):
            if (repo := checked or found.repo) is None:
                raise SquadError(f"squad {found.name} has no repo; give its path")
            note = landing_note(landing) if landing else found.landing
            await self._store.set_repo(found.id, repo, note)
            if checked:
                self._worktrees.retry(found.key)
        return find(await self._store.all(), found.name)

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
        async with self.changing(squad) as (squads, found):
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
        async with self.changing(squad) as (_, found):
            made = [key for key in made_by(found) if sessions and key != keep]
            if busy := [short_name(key) for key in made if self._seats.busy(key)]:
                raise SquadError(
                    f"{', '.join(busy)} still working; try again once idle"
                )
            if found.leader in made:
                # News of a kept worktree would wake the leader about to go.
                await self._worktrees.hand_over(found.key, self._primary)
            await self._store.delete(found.id)
        result = await self._seats.delete(made)
        if found.stopped:
            await self._seats.wake(found.members)
        return result

    async def brief(self, thread_key: str, text: str) -> None:
        """Start a new member on ``text``, sent as chief's mail: it takes no typing."""
        await self._tell(WEB_CHANNEL, thread_key, text)

    def check_leader(self, thread_key: str, channel: str) -> None:
        """Refuse a thread that can't lead a squad.

        Args:
            thread_key: The thread.
            channel: Its channel.

        Raises:
            SquadError: If it is not an owner-only web or iMessage thread.
        """
        self._seats.check_leader(Seat(thread_key, channel, False))
