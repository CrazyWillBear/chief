"""Stop and resume a whole squad: hold its members, tell its leader, wake them.

A squad with a dollar limit is held as soon as its spend reaches the limit: its
leader is told as for a stop, and the owner is alerted once.
"""

from collections.abc import Callable
from dataclasses import replace

from chief.agent.manager import SessionManager
from chief.budget import Budget, SquadSpend
from chief.card_surface import Tell
from chief.peers.envelope import CHIEF
from chief.persistence.squads import Squad, SquadStore
from chief.squads.roster import find, squad_of
from chief.squads.text import SquadError, as_argument
from chief.squads.wake import Wake, wake_held


class SquadStops:
    """Stop and resume a squad's members; the leader keeps running throughout."""

    def __init__(
        self,
        store: SquadStore,
        manager: SessionManager,
        tell: Tell,
        wake: Wake,
        budget: Budget,
        alert: Callable[[str], None],
    ) -> None:
        """Wire the stops; the wake reaches a member's held input after a resume.

        Args:
            store: Holds the squads' stopped flags and limits.
            manager: Finds each session's channel.
            tell: Delivers the notice to a squad's leader.
            wake: Runs a session's held input on the channel it belongs to.
            budget: Totals each squad's spend against its limit.
            alert: Tells the owner that a squad reached its limit and was stopped.
        """
        self._store = store
        self._manager = manager
        self._tell = tell
        self._wake = wake
        self._budget = budget
        self._alert = alert

    async def stop(self, name: str | None, thread_key: str) -> tuple[Squad, bool]:
        """Hold a squad's members at their next model call.

        Args:
            name: The squad; None means the one ``thread_key`` is in.
            thread_key: The thread asking.

        Returns:
            The squad, and whether this stop changed it.

        Raises:
            SquadError: If the name is unknown, or no name is given and the
                thread is in no squad.
        """
        squad = await self._pick(name, thread_key)
        if squad.stopped:
            return squad, False
        return squad, await self._hold(squad)

    async def resume(self, name: str | None, thread_key: str) -> tuple[Squad, bool]:
        """Let a squad's members run again, and wake each with what it was sent.

        Args:
            name: The squad; None means the one ``thread_key`` is in.
            thread_key: The thread asking.

        Returns:
            The squad, and whether this resume changed it.

        Raises:
            SquadError: As for ``stop``; or the squad is at its limit, which
                must be raised or cleared first.
        """
        squad = await self._pick(name, thread_key)
        if await self.at_limit(squad):
            raise SquadError(
                f"squad {squad.name} is at its ${squad.limit_usd:.2f} limit: raise it "
                f"with /squad limit {as_argument(squad.name)} <usd|off> first"
            )
        changed = squad.stopped
        if changed:
            await self._store.set_stopped(squad.id, False)
            await self._notice(
                squad,
                f"Squad {squad.name} was resumed. Its members get what was held "
                "and carry on.",
            )
        await wake_held(self._manager, self._wake, squad.members)
        return squad, changed

    async def set_limit(
        self, name: str | None, limit: float | None, thread_key: str
    ) -> tuple[Squad, bool]:
        """Set or clear a squad's spend limit; a limit its spend has reached holds it.

        Args:
            name: The squad; None means the one ``thread_key`` is in.
            limit: Dollars the squad may spend; None clears the limit.
            thread_key: The thread asking.

        Returns:
            The squad, and whether setting the limit held it.

        Raises:
            SquadError: As for ``stop``.
        """
        squad = await self._pick(name, thread_key)
        await self._store.set_limit(squad.id, limit)
        squad = replace(squad, limit_usd=limit)
        return squad, await self._reached(squad)

    async def spend(self, squad: Squad) -> SquadSpend:
        """Total what the squad's calls have cost, for ``/squad list``."""
        return await self._budget.squad_spend(squad.key)

    async def outside_spend(self, squad: Squad) -> SquadSpend:
        """Total what the squad's chats with others have cost, apart from its limit."""
        return await self._budget.squad_spend(squad.outside_key)

    async def at_limit(self, squad: Squad) -> bool:
        """Whether the squad has a limit and its spend has reached it."""
        limit = squad.limit_usd
        return limit is not None and (await self.spend(squad)).spent >= limit

    async def charged(self, key: str) -> None:
        """Hold a squad that a charge has just brought to its limit.

        Args:
            key: The squad's key, as the charge named it; a squad deleted
                meanwhile holds nothing.
        """
        squad = next((s for s in await self._store.all() if s.key == key), None)
        if squad is not None:
            await self._reached(squad)

    async def _reached(self, squad: Squad) -> bool:
        limit = squad.limit_usd
        if limit is None:
            return False
        spent = (await self.spend(squad)).spent
        if spent < limit or not await self._hold(squad):
            return False
        name = as_argument(squad.name)
        self._alert(
            f"Squad {squad.name} reached its ${limit:.2f} limit at ${spent:.2f} and "
            f"was stopped. Raise the limit with /squad limit {name} <usd|off>, "
            f"then /squad resume {name}."
        )
        return True

    async def _hold(self, squad: Squad) -> bool:
        if not await self._store.set_stopped(squad.id, True):
            return False
        await self._notice(
            squad,
            f"Squad {squad.name} was stopped. Its members' turns end at their next "
            "tool step and anything sent to them is held until /squad resume. "
            "You keep working.",
        )
        return True

    async def _pick(self, name: str | None, thread_key: str) -> Squad:
        squads = await self._store.all()
        if name is not None:
            return find(squads, name)
        squad = squad_of(squads, thread_key)
        if squad is None:
            raise SquadError("name a squad: this chat is in none")
        return squad

    async def _notice(self, squad: Squad, text: str) -> None:
        channel = await self._manager.channel(squad.leader)
        if channel is not None:
            await self._tell(channel, squad.leader, text, CHIEF)
