"""Stop and resume a whole squad: hold its members, tell its leader, wake them."""

from collections.abc import Callable

from chief.agent.manager import SessionManager
from chief.persistence.squads import Squad, SquadStore
from chief.squads.roster import find, squad_of
from chief.squads.service import Tell
from chief.squads.text import SquadError

Wake = Callable[[str, str], None]


class SquadStops:
    """Stop and resume a squad's members; the leader keeps running throughout."""

    def __init__(
        self, store: SquadStore, manager: SessionManager, tell: Tell, wake: Wake
    ) -> None:
        """Wire the stops; the wake reaches a member's held input after a resume.

        Args:
            store: Holds the squads' stopped flags.
            manager: Finds each session's channel.
            tell: Delivers the notice to a squad's leader.
            wake: Runs a session's held input on the channel it belongs to.
        """
        self._store = store
        self._manager = manager
        self._tell = tell
        self._wake = wake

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
        await self._store.set_stopped(squad.id, True)
        await self._notice(
            squad,
            f"Squad {squad.name} was stopped. Its members' turns end at their next "
            "tool step and anything sent to them is held until /squad resume. "
            "You keep working.",
        )
        return squad, True

    async def resume(self, name: str | None, thread_key: str) -> tuple[Squad, bool]:
        """Let a squad's members run again, and wake each with what it was sent.

        Args:
            name: The squad; None means the one ``thread_key`` is in.
            thread_key: The thread asking.

        Returns:
            The squad, and whether this resume changed it.

        Raises:
            SquadError: As for ``stop``.
        """
        squad = await self._pick(name, thread_key)
        changed = squad.stopped
        if changed:
            await self._store.set_stopped(squad.id, False)
            await self._notice(
                squad,
                f"Squad {squad.name} was resumed. Its members get what was held "
                "and carry on.",
            )
        for member in squad.members:
            channel = await self._manager.channel(member)
            if channel is not None:
                self._wake(channel, member)
        return squad, changed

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
            await self._tell(channel, squad.leader, text)
