"""Which sessions may lead or join a squad, and creating one that is missing."""

from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
    Set,
)
from dataclasses import dataclass

from chief.agent.manager import SessionManager
from chief.agent.seeding import create_made
from chief.agent.squad_link import DeleteRefusedError
from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.agent.tool_sets import ToolSets
from chief.agent.wipe import ShieldedError
from chief.hooks.pretool import SessionMadeHook
from chief.owner import deletable
from chief.persistence.chat_schedules import SchedulesChangedError
from chief.persistence.models import ScheduleRow
from chief.persistence.session_dirs import tidy_key
from chief.persistence.squads import Squad
from chief.policy import Audience
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.schedule_text import ended_note
from chief.squads.outcomes import Deletion
from chief.squads.roster import check_free
from chief.squads.text import (
    WEB_PREFIX,
    SquadError,
    WiderError,
    clean_name,
    finished_only,
    reserved_problem,
    short_name,
    short_names,
    subagent_problem,
)
from chief.squads.wake import Wake, wake_held

WEB_CHANNEL = "web"
LEADER_CHANNELS = (WEB_CHANNEL, IMESSAGE_CHANNEL)


@dataclass(frozen=True)
class Seat:
    """A session given a role, and whether it was created for it."""

    thread_key: str
    channel: str
    created: bool

    @property
    def made(self) -> bool:
        """Whether the squad may delete the session along with itself."""
        return self.created and deletable(self.thread_key)


def new_key_problem(thread_key: str, channel: str) -> str | None:
    """Say why no new session may have a thread key; None when one may.

    A subagent's id is no session's key. Beyond that only a web session's name is
    checked: other keys follow rules of their own.

    Args:
        thread_key: The key asked for.
        channel: The channel the session would be on.
    """
    if problem := subagent_problem(thread_key):
        return problem
    bare = channel == WEB_CHANNEL and ":" not in thread_key
    if not (thread_key.startswith(WEB_PREFIX) or bare):
        return None
    try:
        clean_name(short_name(thread_key))
    except SquadError as problem:
        return str(problem)
    return None


def _refusal[**P](check: Callable[P, None], *args: P.args, **kw: P.kwargs) -> str:
    """The words a check refuses with; empty when it passes."""
    try:
        check(*args, **kw)
    except SquadError as problem:
        return str(problem)
    return ""


class Seats:
    """Resolves and deletes the sessions squad changes name; holds no state."""

    def __init__(
        self,
        manager: SessionManager,
        audience: Audience,
        primary: str,
        model_aliases: Set[str],
        wake: Wake,
        proxies: Callable[[], Awaitable[Mapping[str, str]]],
        finished: Callable[[], Awaitable[set[str]]],
        tool_sets: ToolSets,
        on_made: SessionMadeHook | None = None,
    ) -> None:
        """Bind to the sessions.

        Args:
            manager: Finds and creates sessions.
            audience: Tells whether a thread's surface reaches only the owner.
            primary: The owner's primary thread, which may lead but not join.
            model_aliases: Model aliases a created session may use.
            wake: Runs the held input of a session leaving a stopped squad.
            proxies: Maps each session that has a proxy to it.
            finished: Lists the sessions that have finished, which take no role.
            tool_sets: Names the permission groups, and tells which are unusable.
            on_made: Runs for each session an agent's squad creates.
        """
        self._manager = manager
        self._audience = audience
        self._primary = primary
        self._aliases = model_aliases
        self._wake = wake
        self._proxies = proxies
        self._finished = finished
        self._tool_sets = tool_sets
        self._on_made = on_made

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
                a new one can't have that name or model, or it has finished.
        """
        who = tidy_key(who)  # as clean_name stores a new session's name
        if problem := subagent_problem(who):
            raise SquadError(problem)
        for key in (who, WEB_PREFIX + who):
            if (known := await self._manager.channel(key) or channel) is None:
                continue
            if key in await self._finished():
                raise SquadError(finished_only(key))
            if model is not None or effort is not None:
                raise SquadError(
                    f"{short_name(key)} already exists; a model or effort is only "
                    "for a new session (use /model or /effort in it)"
                )
            return Seat(key, known, created=False)
        name = clean_name(short_name(who))
        self._check_model(model)
        return Seat(WEB_PREFIX + name, WEB_CHANNEL, created=True)

    def _check_model(self, model: str | None) -> None:
        """Refuse a model no backend would take."""
        if model is None:
            return
        try:
            validate_model_name(
                model, aliases=self._aliases, default_model=self._manager.default_model
            )
        except UnknownModelError as error:
            raise SquadError(str(error)) from error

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

    def check_groups(self, squad: Squad, maker: str | None) -> None:
        """Refuse a new member while a permission group its squad names is gone.

        Args:
            squad: The squad the new member would join.
            maker: The agent adding it, if one is; it is told why, through its chat.

        Raises:
            SquadError: If a group the squad starts members with is not defined, or
                gives nothing.
        """
        missing = self._tool_sets.unusable(squad.permission_groups)
        if not missing:
            return
        message = (
            f"no new member of squad {squad.name} can be made: its permission groups "
            f"{', '.join(missing)} are not defined, or give nothing; change the "
            "squad's permission groups on its page's Settings tab"
        )
        if maker is not None:
            self._manager.files.add_problem(maker, message)
        raise SquadError(message)

    async def check_wider(
        self, squad: Squad, thread_key: str, approved: Collection[str]
    ) -> None:
        """Refuse a session that has more than a squad starts its members with.

        Args:
            squad: The squad it would join.
            thread_key: A session there already.
            approved: What the owner let it have past that.

        Raises:
            WiderError: If it has something more.
        """
        outside = await self.outside(thread_key)
        sets = self._tool_sets
        wider = sets.beyond(
            squad.permission_groups,
            sets.chosen(thread_key, other_people=outside),
            # Even one an agent took: it can give that back once the session is in.
            sets.added(thread_key),
            self._manager.files.permissions(thread_key),
            other_people=outside,
        )
        if not set(wider) <= set(approved):
            raise WiderError(thread_key, wider)

    async def fill(
        self,
        seat: Seat,
        model: str | None,
        effort: str | None,
        creator: str | None = None,
        groups: Sequence[str] = (),
    ) -> None:
        """Make sure a seat's session exists, once every check has passed.

        Args:
            seat: The seat from :meth:`find`.
            model: A new session's model.
            effort: A new session's reasoning effort.
            creator: The agent thread creating the squad, if an agent is; a new
                session records it as its maker.
            groups: The permission groups a new session starts with; see
                :func:`create_made`.

        Raises:
            SquadError: If the model is unknown, the name was just taken, or the
                maker has none of ``groups``.
        """
        self._check_model(model)
        try:
            created = await create_made(
                self._manager,
                self._aliases,
                seat.thread_key,
                seat.channel,
                creator,
                self._on_made,
                model=model,
                effort=effort,
                groups=groups,
            )
        except OSError as error:
            raise SquadError(
                f"{short_name(seat.thread_key)} not made: {error}"
            ) from error
        if seat.created and not created:
            raise SquadError(f"{short_name(seat.thread_key)} just appeared; try again")

    async def delete(
        self,
        threads: Iterable[str],
        *,
        keep_commands: bool = False,
        shown: Mapping[str, Sequence[str]] | None = None,
    ) -> Deletion:
        """Delete sessions a squad made, except a guarded one or a new leader.

        Args:
            threads: The sessions' thread keys.
            keep_commands: Leave their own commands running; their wakes end either way.
            shown: The ids of each one's schedules that were listed, if they
                were; a session with others is not deleted.

        Returns:
            Which sessions went, which could not be deleted, which are guarded, and
            the schedules that ended with each.
        """
        result = Deletion([], [])
        for thread_key in threads:
            ended: list[ScheduleRow] = []
            try:
                gone = await self._manager.delete(
                    thread_key,
                    keep_commands=keep_commands,
                    ended=ended,
                    shown=None if shown is None else shown.get(thread_key, ()),
                )
            # Just now it began leading another squad, or got or lost a schedule.
            except (DeleteRefusedError, SchedulesChangedError):
                gone = False
            except ShieldedError:
                result.shielded.append(thread_key)
                continue
            if note := ended_note(short_name(thread_key), ended):
                result.schedules.append(note)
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

    def owner_only(self, seat: Seat) -> bool:
        """Tell whether a session is a web or iMessage thread only the owner is on.

        Args:
            seat: The session.
        """
        return seat.channel in LEADER_CHANNELS and self._audience(
            seat.channel, seat.thread_key
        )

    async def outside(self, thread_key: str, *, gone: bool = False) -> bool:
        """Tell whether someone other than the owner is in a session's chat.

        Chief, the owner and a deleted session have no channel.

        Args:
            thread_key: The session.
            gone: What to answer for one with no channel.
        """
        channel = await self._manager.channel(thread_key)
        return gone if channel is None else not self._audience(channel, thread_key)

    def check_leader(self, seat: Seat) -> None:
        """Refuse a session that can't lead a squad.

        Args:
            seat: The session.

        Raises:
            SquadError: If it is not an owner-only web or iMessage thread, or is
                keyed as chief itself.
        """
        if problem := reserved_problem(seat.thread_key):
            raise SquadError(problem)
        if not self.owner_only(seat):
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
        talks: bool,
        leader: str | None = None,
        channel: str | None = None,
        into: Squad | None = None,
    ) -> Seat:
        """Find a session that is to join a squad, or refuse it.

        Args:
            squads: Every squad; the session may be in none of them.
            who: The session's name or thread key.
            model: The model asked for, which only a new session may be given.
            effort: The effort asked for, likewise.
            talks: Whether the squad's members may talk to each other.
            leader: The squad's leader, which may not also join it.
            channel: The channel ``who`` will have, if it is yet to be made.
            into: The squad it is to join, if that one is made already.

        Returns:
            The session's seat; nothing is written.

        Raises:
            SquadError: If the session can't join, or it is ``leader``.
        """
        seat = await self.find(who, model, effort, channel)
        check_free(squads, seat.thread_key, into)
        problem = await self.member_problem(seat.thread_key, seat.channel, talks=talks)
        if problem is not None:
            raise SquadError(problem)
        if seat.thread_key == leader:
            raise SquadError(f"{short_name(leader)} can't join the squad it leads")
        return seat

    async def member_problem(
        self, thread_key: str, channel: str, *, talks: bool
    ) -> str | None:
        """Say why a thread can't be a member; None when it can.

        A web chat can always be one. An iMessage chat with someone else can be one
        only while the squad's members can't talk to each other.

        Args:
            thread_key: The thread.
            channel: Its channel.
            talks: Whether the squad's members may talk to each other.
        """
        proxies = await self._proxies()
        return self._member_problem(thread_key, channel, proxies, talks=talks)

    async def problems(self, squads: Sequence[Squad]) -> dict[str, dict[str, str]]:
        """Say why sessions can't lead a new squad or join one, before anyone asks.

        Args:
            squads: Every squad.

        Returns:
            For each session refused something, the refusal of each: ``lead`` a new
            squad, ``join`` one, and ``join_closed`` one whose members can't talk to
            each other. They are the words :meth:`joining` and :meth:`check_leader`
            refuse with.
        """
        proxies = await self._proxies()
        web = self._primary.startswith(WEB_PREFIX)
        # The primary thread shows in the sidebar before it has a row.
        primary = {self._primary: WEB_CHANNEL if web else IMESSAGE_CHANNEL}
        found = {}
        for key, channel in (primary | await self._manager.channels()).items():
            taken = _refusal(check_free, squads, key)
            problems = {
                "lead": taken
                or _refusal(self.check_leader, Seat(key, channel, created=False)),
                "join": taken
                or self._member_problem(key, channel, proxies, talks=True),
                "join_closed": taken
                or self._member_problem(key, channel, proxies, talks=False),
            }
            if told := {role: text for role, text in problems.items() if text}:
                found[key] = told
        return found

    async def warnings(self) -> dict[str, list[str]]:
        """List the sessions a drop into a squad has something to warn of.

        Returns:
            ``proxied``: those with a proxy, which joining drops. ``outside``: those
            whose chats have other people in them, who could learn a squad's
            Instructions.md.
        """
        channels = await self._manager.channels()
        return {
            "proxied": sorted(await self._proxies()),
            "outside": sorted(
                key
                for key, channel in channels.items()
                if not self._audience(channel, key)
            ),
        }

    def _member_problem(
        self, thread_key: str, channel: str, proxies: Mapping[str, str], *, talks: bool
    ) -> str | None:
        """As :meth:`member_problem`, with the proxies already read."""
        if problem := reserved_problem(thread_key):
            return problem
        if thread_key == self._primary:
            name = "Main" if thread_key == "web:main" else short_name(thread_key)
            return (
                f"{name} is your main chat: it can lead a squad but can't be a member"
            )
        if channel != WEB_CHANNEL:
            if channel != IMESSAGE_CHANNEL:
                return (
                    f"{thread_key} can't be a member: only web and iMessage chats can"
                )
            if self._audience(channel, thread_key):
                return (
                    f"{thread_key} can't be a member: your own iMessage thread can "
                    "lead a squad or be a proxy, but not join one"
                )
            if talks:
                return (
                    f"{thread_key} has other people in it. It can join only a squad "
                    "where members can't talk to each other. The owner can turn that "
                    "off on the squad page"
                )
        if served := [key for key, proxy in proxies.items() if proxy == thread_key]:
            return (
                f"{short_name(thread_key)} can't be a member: it is the proxy for "
                f"{short_names(served)}"
            )
        return None
