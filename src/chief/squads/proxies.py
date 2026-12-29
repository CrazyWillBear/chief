"""Which session speaks to the owner for another, and who may be one."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial

from chief.agent.manager import SessionManager
from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.approvals import Approval
from chief.gate_cards import AskApproval
from chief.persistence.squads import Squad, SquadStore
from chief.squads.cards import proxy_question
from chief.squads.proxy_text import proxy_state
from chief.squads.roster import squad_of
from chief.squads.seats import WEB_CHANNEL, Seat, Seats
from chief.squads.text import (
    WEB_PREFIX,
    SquadError,
    reserved_problem,
    short_name,
    short_names,
)
from chief.squads.view import SquadView
from chief.tools import ToolContext

ON, OFF = "on", "off"


class SquadProxies(SquadView):
    """Reads and changes sessions' proxies, under the lock squad changes hold."""

    def __init__(
        self,
        store: SquadStore,
        lock: AbstractAsyncContextManager[set[str]],
        manager: SessionManager,
        seats: Seats,
        primary: str,
        tell_owner: Callable[[str], Awaitable[None]],
    ) -> None:
        """Bind to the stored proxies.

        Args:
            store: Holds the squads and the proxies.
            lock: The lock squad changes hold.
            manager: Finds and creates sessions.
            seats: Resolves the sessions a change names.
            primary: The owner's primary thread, the default proxy.
            tell_owner: Tells the owner that sessions lost their proxy.
        """
        super().__init__(store, lock)
        self._manager = manager
        self._seats = seats
        self._primary = primary
        self._tell_owner = tell_owner

    @asynccontextmanager
    async def deleting(self, thread_key: str) -> AsyncIterator[None]:
        """Hold squads still while a session is deleted.

        The owner is told of any session that loses its proxy with it.

        Args:
            thread_key: The session about to go.

        Raises:
            DeleteRefusedError: If it leads a squad that still has members.
        """
        async with super().deleting(thread_key):
            proxies = await self._store.proxies()
            yield
        orphans = [key for key, proxy in proxies.items() if proxy == thread_key]
        # A delete is also refused mid-turn, after this was entered.
        if orphans and await self._manager.channel(thread_key) is None:
            await self._tell_owner(
                f"{short_name(thread_key)} was deleted, and it spoke to you for "
                f"{short_names(orphans)}. Read and answer them in their own chats "
                "now, or choose another with /proxy."
            )

    async def check_proxy(
        self, who: str, through: str, channel: str | None = None
    ) -> tuple[str, str | None]:
        """Work out a proxy change without making it.

        Args:
            who: The session's name or thread key.
            through: ``on`` for the owner's primary thread, ``off`` for none, or
                the name or thread key of the session to speak for it.
            channel: The channel ``who`` is known to have, with or without a row.

        Returns:
            The session's thread key, and its proxy's or None.

        Raises:
            SquadError: If the session can't have a proxy, or not that one.
        """
        seat, proxy = await self._resolve(who, through, channel)
        return seat.thread_key, _key(proxy)

    async def set_proxy(
        self, who: str, through: str, channel: str | None = None
    ) -> tuple[str, str | None]:
        """Set or clear the session that speaks to the owner for another.

        Args:
            who: The session's name or thread key.
            through: As for :meth:`check_proxy`.
            channel: The channel ``who`` is known to have, with or without a row.

        Returns:
            The session's thread key, and its proxy's or None.

        Raises:
            SquadError: If the session can't have a proxy, or not that one.
        """
        async with self._held:
            seat, proxy = await self._resolve(who, through, channel)
            await self._store_proxy(seat, proxy)
        return seat.thread_key, _key(proxy)

    async def ask_proxy(
        self, ask: AskApproval | None, context: ToolContext, who: str, through: str
    ) -> str:
        """Show or change a session's proxy for an agent, asking the owner first.

        Args:
            ask: The shared approval-card path; without it every change is refused.
            context: The calling session.
            who: The session's name or thread key.
            through: As for :meth:`check_proxy`; empty changes nothing.

        Returns:
            How the session reaches the owner now, or that the owner refused.

        Raises:
            SquadError: If the change can't be made, or not by this caller.
        """
        channel = context.channel if who == context.thread_key else None
        if not through:
            key = (await self._existing(who, channel)).thread_key
            return proxy_state(key, await self.proxy_of(key))
        key, proxy = await self.check_proxy(who, through, channel)
        if problem := await self.reach_problem(context.thread_key, key):
            raise SquadError(problem)
        if proxy == await self.proxy_of(key):
            return f"{proxy_state(key, proxy)} already"
        # A proxy's words count as instructions, so nothing may skip this card.
        question = partial(proxy_question, key, proxy)
        if (
            ask is None
            or await ask(context, question, "change a session's proxy") is Approval.DENY
        ):
            return "proxy not changed: the owner did not approve it"
        return proxy_state(*await self.set_proxy(key, proxy or OFF, channel))

    async def proxy_choices(self, thread_key: str) -> list[str]:
        """List the sessions that may be a thread's proxy, the primary one first.

        Args:
            thread_key: The thread.

        Returns:
            Their thread keys; none when the thread can't have a proxy.
        """
        squads, proxies = await self._store.all(), await self._store.proxies()
        channel = await self._manager.channel(thread_key) or ""
        if _target_problem(Seat(thread_key, channel, False), squads, proxies):
            return []
        primary = self._primary_seat()
        others = [
            Seat(row["thread"], row["channel"], False)
            for row in await self._manager.list_sessions()
            if row["thread"] != self._primary
        ]
        return [
            seat.thread_key
            for seat in (primary, *others)
            if self._proxy_problem(thread_key, seat, squads, proxies) is None
        ]

    def _primary_seat(self) -> Seat:
        # It may have no session row until the owner first writes there.
        web = self._primary.startswith(WEB_PREFIX)
        return Seat(self._primary, WEB_CHANNEL if web else IMESSAGE_CHANNEL, False)

    async def _resolve(
        self, who: str, through: str, channel: str | None
    ) -> tuple[Seat, Seat | None]:
        seat = await self._existing(who, channel)
        squads, proxies = await self._store.all(), await self._store.proxies()
        if problem := _target_problem(seat, squads, proxies):
            raise SquadError(problem)
        if through == OFF:
            return seat, None
        if through in (ON, self._primary):
            proxy = self._primary_seat()
        else:
            proxy = await self._existing(through)
        problem = self._proxy_problem(seat.thread_key, proxy, squads, proxies)
        if problem:
            raise SquadError(problem)
        return seat, proxy

    async def _existing(self, who: str, channel: str | None = None) -> Seat:
        seat = await self._seats.find(who, None, None, channel)
        if seat.created:
            raise SquadError(f"there is no session called {who!r}")
        return seat

    async def _store_proxy(self, seat: Seat, proxy: Seat | None) -> None:
        """Store a checked proxy, making sure both sessions have a row."""
        await self._manager.create(seat.thread_key, seat.channel)
        if proxy is not None:
            await self._manager.create(proxy.thread_key, proxy.channel)
        await self._store.set_proxy(seat.thread_key, _key(proxy))

    def _proxy_problem(
        self,
        thread_key: str,
        proxy: Seat,
        squads: Sequence[Squad],
        proxies: Mapping[str, str],
    ) -> str | None:
        """Say why a session can't speak to the owner for a thread, or None."""
        if problem := reserved_problem(proxy.thread_key):
            return problem
        name = short_name(proxy.thread_key)
        if proxy.thread_key == thread_key:
            return f"{name} can't be its own proxy"
        if not self._seats.owner_only(proxy):
            return (
                f"{name} can't be a proxy: a proxy is a web chat or your own "
                "iMessage thread"
            )
        squad = squad_of(squads, proxy.thread_key)
        if squad is not None and squad.leader != proxy.thread_key:
            return f"{name} can't be a proxy: it is a member of squad {squad.name}"
        if proxy.thread_key in proxies:
            return f"{name} can't be a proxy: it reaches you through one itself"
        return None


def _key(seat: Seat | None) -> str | None:
    return None if seat is None else seat.thread_key


def _target_problem(
    seat: Seat, squads: Sequence[Squad], proxies: Mapping[str, str]
) -> str | None:
    """Say why a session can't have a proxy, or None when it can."""
    name = short_name(seat.thread_key)
    squad = squad_of(squads, seat.thread_key)
    if squad is not None and squad.leader != seat.thread_key:
        return (
            f"{name} can't have a proxy: it is a member of squad {squad.name}, and "
            f"reaches you through its leader, {short_name(squad.leader)}"
        )
    if seat.channel != WEB_CHANNEL:
        return f"{name} can't have a proxy: only web chats can"
    if served := [key for key, proxy in proxies.items() if proxy == seat.thread_key]:
        return f"{name} can't have a proxy: it is one, for {short_names(served)}"
    return None
