"""The steps that set a chat up with another person or group, and their undo."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Set
from dataclasses import dataclass, replace

from chief.agent.manager import SessionManager
from chief.agent.seeding import copied_limits, create_made
from chief.agent.tool_blocks import tools_named
from chief.agent.tool_names import SEND_MSG
from chief.agent.tool_sets import ToolSets
from chief.chats.channel import ChatChannel, ChatError, ChatTarget
from chief.config.schema import TEXTING
from chief.hooks.pretool import SessionMadeHook
from chief.monitors.predicate import watches_only
from chief.monitors.service import MonitorService
from chief.monitors.transcript import quote
from chief.permissions import Permissions, read_permissions
from chief.persistence.models import MonitorRow, Stored, stored_words
from chief.persistence.session_files import LOCKED_TOOLS
from chief.persistence.squads import Squad
from chief.squads.cards import KEEPS_CARDS_NOTE, outside_note, wider_note
from chief.squads.instructions import has_instructions
from chief.squads.roster import squad_of
from chief.squads.service import SquadService
from chief.squads.text import SquadError
from chief.web.chat_names import NAME_MAX, contact_name

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatRequest:
    """What an agent asked for.

    Attributes:
        caller: The thread asking.
        who: The person or group, as the owner would say it.
        name: What to call a person who has no name yet; "" for none given.
        tools: The permission group the chat gets; "" for the usual one.
        squad: The squad it joins; "" for none.
    """

    caller: str
    who: str
    name: str = ""
    tools: str = ""
    squad: str = ""


@dataclass(frozen=True)
class Watch:
    """A monitor there already for a chat.

    Attributes:
        id: Its number.
        wake_channel: The channel of the session it wakes.
        wake_thread: The session it wakes.
        everywhere: Whether it also fires on what the person says in groups.
        judged: Whether a judge picks which messages it wakes on.
        description: What each wake tells the session it is for.
        instruction: What its judge is asked; "" for none.
        stored: All it did when planned; it is moved only while it still does.
    """

    id: int
    wake_channel: str
    wake_thread: str
    everywhere: bool
    judged: bool
    description: str
    instruction: str
    stored: Stored


@dataclass(frozen=True)
class ChatPlan:
    """What setting a chat up would do, worked out before anything is changed.

    Attributes:
        target: The person or group, under the name the chat will have.
        saves_name: Whether that name is new to the channel.
        exists: Whether the chat has a session already.
        had: The permission groups that session is on now; empty for a new one.
        lists: The permission groups it will be on.
        watch: The monitor to reuse, None to make one.
        squad: The squad it will join, None for none.
        stays_in: The name of the asked-for squad when it is in it already.
        on: The tools the chat has of its own, on top of its groups.
        permissions: The chat's own permissions, which beat its groups'; for a new
            one, those it will get.
        namesakes: The addresses of the people who have the new name already.
        unasked: Whether the chat would message the owner's own chats with no card,
            as its file says from before.
    """

    target: ChatTarget
    saves_name: bool
    exists: bool
    had: tuple[str, ...]
    lists: tuple[str, ...]
    watch: Watch | None
    squad: Squad | None
    stays_in: str
    on: tuple[str, ...]
    permissions: Permissions
    namesakes: tuple[str, ...]
    unasked: bool


class _Undo:
    """What this call did so far, to take back in reverse."""

    def __init__(self) -> None:
        self._steps: list[tuple[str, Callable[[], Awaitable[object]]]] = []

    def add(self, what: str, step: Callable[[], Awaitable[object]]) -> None:
        self._steps.append((what, step))

    async def run(self) -> tuple[list[str], list[str]]:
        """Take every step back; name those taken back and those that could not be.

        A step that answers False found nothing of this call's to take back.
        """
        done, left = [], []
        for what, step in reversed(self._steps):
            try:
                if await step() is not False:
                    done.append(what)
            except Exception as error:
                logger.exception("could not undo a chat's set-up: %s", what)
                left.append(f"{what} ({error})")
        return done, left


class ChatSetup:
    """Sets chats up on one channel, one at a time, wholly or not at all."""

    def __init__(
        self,
        channel: ChatChannel,
        manager: SessionManager,
        tool_sets: ToolSets,
        monitors: MonitorService,
        squads: SquadService,
        model_aliases: Set[str],
        on_made: SessionMadeHook,
        max_members: int,
        keeps_cards: Callable[[str], Awaitable[bool]],
    ) -> None:
        """Hold the services the steps use.

        Args:
            channel: The kind of messaging the chats are on.
            manager: Makes and deletes sessions.
            tool_sets: Names the permission groups and sets a chat's.
            monitors: Makes, re-points and deletes monitors.
            squads: Adds a chat to a squad.
            model_aliases: Model aliases a made session may use.
            on_made: Runs the ``session_made`` hooks.
            max_members: Most members a squad takes without the owner's approval.
            keeps_cards: Whether the owner took a thread out of auto mode.
        """
        self._channel = channel
        self._manager = manager
        self._tool_sets = tool_sets
        self._monitors = monitors
        self._squads = squads
        self._aliases = model_aliases
        self._on_made = on_made
        self.set_max_members(max_members)
        self._keeps_cards = keeps_cards
        self._lock = asyncio.Lock()

    def set_max_members(self, max_members: int) -> None:
        """Change the member limit the card says a squad is at.

        Args:
            max_members: Most members a squad takes without the owner's approval.
        """
        self._max_members = max_members

    async def plan(self, request: ChatRequest) -> ChatPlan:
        """Work out what a request would do; nothing is changed.

        Args:
            request: What was asked for.

        Raises:
            ChatError: If it can't be done.
        """
        found = await self._reachable(request.caller, request.who)
        target = _named(found, request.name)
        key = found.thread_key
        channel = await self._manager.channel(key)
        if channel not in (None, self._channel.name):
            raise ChatError(f"{key} is already a chat on {channel}")
        exists, new_name = channel is not None, target != found
        had = self._lists_now(key) if exists else ()
        if request.tools and self._tool_sets.unusable([request.tools]):
            names = ", ".join(self._tool_sets.list_names())
            raise ChatError(
                f"no permission group {request.tools!r} (there are {names})"
            )
        squad, stays_in = await self._squad(request, key)
        if squad and not exists:
            self._check_start(squad, request.tools)
        lists = (request.tools,) if request.tools else had if exists else (TEXTING,)
        return ChatPlan(
            target=target,
            saves_name=new_name,
            exists=exists,
            had=had,
            lists=lists,
            watch=await self._watch(key),
            squad=squad,
            stays_in=stays_in,
            on=self._own_tools(key) if exists else (),
            permissions=(
                self._manager.files.permissions(key)
                if exists
                else await self._new_permissions(request.caller, key)
            ),
            namesakes=(
                tuple(await self._channel.named(target.name)) if new_name else ()
            ),
            unasked=exists and self._sends_unasked(key, lists),
        )

    async def squad_notes(self, plan: ChatPlan) -> list[str]:
        """Say what the owner should weigh before the chat joins its squad.

        Args:
            plan: From :meth:`plan`.
        """
        if (squad := plan.squad) is None:
            return []
        notes = [outside_note(squad, has_instructions(squad.key))]
        if len(squad.members) >= self._max_members:
            notes.append(f"It is at its limit of {self._max_members} members.")
        if plan.exists and await self._keeps_cards(plan.target.thread_key):
            notes.append(KEEPS_CARDS_NOTE)
        if wider := self._tool_sets.beyond(
            squad.permission_groups,
            plan.lists,
            # Even one an agent took: it can give that back once the chat is in.
            self._tool_sets.added(plan.target.thread_key) if plan.exists else (),
            plan.permissions,
            other_people=True,
        ):
            notes.append(wider_note(squad, wider))
        return notes

    async def carry_out(self, request: ChatRequest, approved: ChatPlan) -> None:
        """Set the chat up, or change nothing.

        Args:
            request: What was asked for.
            approved: Its plan, as the owner approved it.

        Raises:
            ChatError: If something the plan rests on has changed, or a step failed;
                what this call did is undone, and the message names anything that
                could not be.
        """
        async with self._lock:
            if await self.plan(request) != approved:
                raise ChatError(
                    "something about that chat changed while the owner was asked; "
                    "nothing was changed, so try again"
                )
            undo = _Undo()
            try:
                await self._make_session(request.caller, approved, undo)
                await self._choose_tools(approved, undo)
                await self._save_name(approved, undo)
                await self._start_watch(approved, undo)
                await self._join_squad(request.caller, approved)
            except BaseException as error:  # a shutdown's cancel must undo as well
                done, left = await undo.run()
                if not isinstance(error, Exception):
                    raise
                logger.warning("a chat's set-up failed", exc_info=True)
                if left:
                    kept = f"could not undo: {'; '.join(left)}"
                elif done:
                    kept = f"all undone ({', '.join(done)})"
                else:
                    kept = "nothing was changed"
                raise ChatError(f"the set-up failed: {error}; {kept}") from error

    async def stop(self, caller: str, who: str) -> str:
        """Stop waking a chat's session on its messages; the chat itself stays.

        Args:
            caller: The thread asking.
            who: The person or group.

        Returns:
            What was stopped.

        Raises:
            ChatError: If there is no such person or group, or the caller may not
                change that chat.
        """
        async with self._lock:
            target = await self._reachable(caller, who)
            key = target.thread_key
            mine = [
                row.id
                for row in await self._monitors_of(key)
                if row.wake_thread == key and await self._monitors.delete(row.id)
            ]
            others = [
                f"#{row.id}"
                for row in await self._monitors.list_monitors()
                if row.wake_thread == key or watches_only(row.predicate, key)
            ]
        called = target.name or key
        done = (
            f"stopped watching {called}; the chat and its history stay"
            if mine
            else f"{called}'s chat was not being watched"
        )
        # One that watches more, or wakes another session, isn't this tool's to end.
        rest = f". These monitors to do with it stay: {', '.join(others)}"
        return done + (rest if others else "")

    async def _reachable(self, caller: str, who: str) -> ChatTarget:
        """Find a person or group whose chat the caller may change."""
        target = await self._channel.find(who)
        if problem := await self._squads.reach_problem(caller, target.thread_key):
            raise ChatError(problem)
        return target

    def _lists_now(self, key: str) -> tuple[str, ...]:
        files = self._manager.files
        problem = files.unusable(key)
        if problem or files.tools(key) is LOCKED_TOOLS:
            raise ChatError(
                f"{files.settings_path(key)} can't be used, so its tool list can't be "
                f"told: {problem or 'its tools block is bad'}; fix it first"
            )
        return tuple(self._tool_sets.chosen(key, other_people=True))

    def _own_tools(self, key: str) -> tuple[str, ...]:
        off = self._tool_sets.off(key)
        on = tools_named(self._manager.files.tools(key), "on")
        return tuple(tool for tool in on if tool not in off)

    def _sends_unasked(self, key: str, lists: tuple[str, ...]) -> bool:
        """Whether a chat on these lists keeps an On for messaging the owner's chats."""
        sets = self._tool_sets
        return (
            SEND_MSG in sets.added(key, "unasked")
            and SEND_MSG not in sets.off(key)
            and (
                SEND_MSG in sets.added(key)
                or any(sets.offers(name, SEND_MSG) for name in lists)
            )
        )

    async def _new_permissions(self, caller: str, key: str) -> Permissions:
        """The permissions a new chat gets of its own: those copied from its maker."""
        try:
            limits = self._manager.files.limits_of(caller)
            copied = await copied_limits(
                self._manager, limits, caller, key, self._channel.name
            )
        except OSError as error:
            raise ChatError(f"{key} can't get a chat: {error}") from error
        return read_permissions(copied.get("permissions", {}))[0]

    async def _squad(self, request: ChatRequest, key: str) -> tuple[Squad | None, str]:
        """The squad to join, or the name of the one it is in already."""
        if not request.squad:
            return None, ""
        now = squad_of(await self._squads.all(), key)
        if now is not None and now.name.casefold() == request.squad.casefold():
            return None, now.name
        try:
            squad = await self._squads.check_joining(
                request.squad, key, self._channel.name
            )
        except SquadError as error:
            raise ChatError(str(error)) from error
        if squad.leader != request.caller:
            raise ChatError(f"only the leader of squad {squad.name} can add to it")
        return squad, ""

    def _check_start(self, squad: Squad, asked: str) -> None:
        """Refuse a new member a group its squad's starting ones don't cover."""
        default = squad.permission_groups
        # Naming none, or the one every chat with other people starts on, is no ask.
        if not default or asked in ("", TEXTING):
            return
        if not self._tool_sets.covers(default, asked, other_people=True):
            raise ChatError(
                f"squad {squad.name}'s permission groups for new members "
                f"({', '.join(default)}) don't cover {asked}; leave tools out, and "
                "the owner can give that member more in its settings"
            )

    async def _monitors_of(self, key: str) -> list[MonitorRow]:
        return [
            row
            for row in await self._monitors.list_monitors()
            if row.watch_channel == self._channel.name
            and watches_only(row.predicate, key)
        ]

    async def _watch(self, key: str) -> Watch | None:
        """The monitor to reuse: one that wakes the chat's session already, if any."""
        rows = sorted(await self._monitors_of(key), key=lambda r: r.wake_thread != key)
        if not rows:
            return None
        row = rows[0]
        scope = row.predicate.get("scope")
        by_sender = row.predicate.get("field") == "sender" or (
            isinstance(scope, dict) and "sender" in scope
        )
        judged = row.predicate.get("kind") == "classifier"
        return Watch(
            row.id,
            row.wake_channel,
            row.wake_thread,
            by_sender,
            judged,
            row.description,
            str(row.predicate.get("instruction", "")),
            stored_words(row),
        )

    async def _make_session(self, caller: str, plan: ChatPlan, undo: _Undo) -> None:
        if plan.exists:
            return
        key = plan.target.thread_key
        somebody_elses = False

        async def delete() -> bool:
            if somebody_elses or await self._manager.channel(key) is None:
                return False
            if not await self._manager.delete(key):
                raise ChatError("it is in the middle of a turn")
            return True

        # Before the step, which can fail once the session is there.
        undo.add("the new session", delete)
        if not await create_made(
            self._manager,
            self._aliases,
            key,
            self._channel.name,
            caller,
            self._on_made,
        ):
            somebody_elses = True
            raise ChatError(f"a chat for {key} just appeared; try again")

    async def _choose_tools(self, plan: ChatPlan, undo: _Undo) -> None:
        key, files = plan.target.thread_key, self._manager.files
        now = tuple(self._tool_sets.chosen(key, other_people=True))
        if now == plan.lists:
            return
        before = files.tools(key)

        async def restore() -> None:
            # Whole: changing the list back would lose the tools added on top of it.
            files.set_limits(key, {"tools": before})

        files.set_tools_list(key, list(plan.lists))
        undo.add("its tool list", restore)

    async def _save_name(self, plan: ChatPlan, undo: _Undo) -> None:
        if not plan.saves_name:
            return
        key, name = plan.target.thread_key, plan.target.name
        await self._channel.save_name(key, name)
        undo.add("its name", lambda: self._channel.forget_name(key, name))

    async def _start_watch(self, plan: ChatPlan, undo: _Undo) -> None:
        key, channel, watch = plan.target.thread_key, self._channel.name, plan.watch
        # Never a group's name: its people choose it, and a wake shows this text
        # outside the frame that marks their words as untrusted.
        words = (
            f"a new message in this chat ({quote(key)}); "
            f"answer it with {self._channel.answer_with}"
        )
        if watch is None:
            made = await self._monitors.create(
                description=words,
                watch_channel=channel,
                wake_channel=channel,
                wake_thread=key,
                predicate=self._channel.watch(key),
            )
            undo.add("its monitor", lambda: self._monitors.delete(made))
        elif watch.wake_thread != key:
            # The words there were written for another session.
            await self._point(watch.id, channel, key, words, watch.stored)
            undo.add(
                "whom its monitor wakes",
                lambda: self._point(
                    watch.id, watch.wake_channel, watch.wake_thread, watch.description
                ),
            )

    async def _point(
        self,
        monitor_id: int,
        channel: str,
        thread: str,
        words: str,
        stored: Stored | None = None,
    ) -> None:
        # As the default: that one is taken as it is, even if its session is gone.
        status, _ = await self._monitors.retarget(
            monitor_id, None, channel, thread, stored, description=words
        )
        if status != "ok":
            why = "it changed since the owner was asked" if status == "changed" else ""
            raise ChatError(f"monitor #{monitor_id} was not moved: {why or status}")

    async def _join_squad(self, caller: str, plan: ChatPlan) -> None:
        """Join the squad, last: taking its only member out again would delete it."""
        if plan.squad is None:
            return
        key = plan.target.thread_key
        try:
            # The owner's card asked everything an add asks, so no check asks again.
            await self._squads.add(
                plan.squad.name, key, approved=plan.squad, origin=caller
            )
        except Exception:
            # What follows a stored change can fail too, and must not undo it.
            joined = squad_of(await self._squads.all(), key)
            if joined is None or joined.key != plan.squad.key:
                raise
            logger.exception("%s joined %s, but not cleanly", key, joined.name)


def _named(target: ChatTarget, name: str) -> ChatTarget:
    """Give a person with no name yet the one asked for."""
    given = bool(name.strip())
    clean = contact_name(name, len(name))
    if target.is_group:
        if given:
            raise ChatError("a group keeps the name it has in the app; leave name out")
        return target
    if target.name:
        if given and (clean or "").casefold() != target.name.casefold():
            raise ChatError(
                f"{target.thread_key} is {target.name} in the contacts; leave name "
                "out, or change it there first"
            )
        return target
    if not given:
        raise ChatError(f"{target.thread_key} has no name yet: say it with name")
    if clean is None or len(clean) > NAME_MAX:
        raise ChatError(f"{name!r} can't be a chat's name, or is over {NAME_MAX} long")
    return replace(target, name=clean)
