"""Session manager: one Session per thread, N turns concurrent overall.

styleguide: file-length — one cohesive SessionManager (lifecycle plus the
per-thread overrides it owns); splitting it would scatter one lifecycle.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import replace
from functools import partial
from math import inf
from pathlib import Path
from typing import Any

from chief.agent.compaction import Compactor, CompactResult
from chief.agent.first_setup import FirstSetup
from chief.agent.inbox import WokenBy
from chief.agent.mcp_globs import McpGlobs
from chief.agent.model_defaults import ModelDefaults
from chief.agent.prompt import ONBOARDING_SUFFIX
from chief.agent.reach import reach_text
from chief.agent.restart_gate import RestartGate
from chief.agent.session import (
    INTERRUPTED_RESULT,
    ChatDeletedError,
    Session,
    unanswered_calls,
)
from chief.agent.squad_link import DeleteRefusedError, NoSquads, SquadLink
from chief.agent.text_owner import IMESSAGE_CHANNEL, TEXT_REPLY, only_text_owner
from chief.agent.timestamps import tool_message
from chief.agent.tool_sets import ToolSets
from chief.agent.wipe import (
    Actor,
    ShieldedError,
    StoreWipe,
    wipe_thread,
)
from chief.budget import Budget
from chief.config import FIRST_PROFILE, ProfileSpec, save_default_profile
from chief.home import code_dir
from chief.hooks import HookRegistry
from chief.owner import MAIN_STAYS, WEB_MAIN, deletable
from chief.persistence.models import ScheduleRow
from chief.persistence.session_files import INSTRUCTIONS_FILE, SessionFiles
from chief.persistence.store import MessageStore
from chief.policy import Audience
from chief.provider.base import Provider
from chief.provider.model_names import ModelNames
from chief.schedule_text import ScheduleNotes, schedules_block
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)


_MAIN_PROTECTED = "Main is always guarded and verified"


class VerifiedError(Exception):
    """A verify or unguard the owner's rules refuse; the text says why."""


# Builds the (possibly gated) tool dispatcher for one session's context.
ToolsFactory = Callable[[str, str], ToolDispatcher]
# Shipped with the code; a new iMessage thread's Instructions.md is copied from it.
IMESSAGE_TEMPLATE = Path("core-sessions") / "imessage" / INSTRUCTIONS_FILE


class SessionManager:
    """Creates, caches, and resumes per-thread sessions."""

    def __init__(
        self,
        *,
        provider: Provider,
        tools_factory: ToolsFactory,
        store: MessageStore,
        default_model: str,
        default_effort: str | None = None,
        system_prompt: str,
        setup: FirstSetup | None = None,
        max_concurrent: int,
        max_concurrent_members: int | None = None,
        budget: Budget | None = None,
        downgrade_model: str | None = None,
        model_names: ModelNames | None = None,
        compactor: Compactor | None = None,
        restart_gate: RestartGate | None = None,
        soul_reader: Callable[[], str] | None = None,
        instructions_reader: Callable[[], str] | None = None,
        skills_reader: Callable[[], str] | None = None,
        hooks: HookRegistry | None = None,
        hooks_timeout_seconds: float = 10.0,
        on_turn_end: Callable[[str], Awaitable[object]] | None = None,
        files: SessionFiles | None = None,
        tool_sets: ToolSets | None = None,
        audience: Audience | None = None,
        phone: str | None = None,
    ) -> None:
        """Wire the shared dependencies every session is built from.

        Args:
            provider: Model provider shared by all sessions.
            tools_factory: Builds a session's tool dispatcher from
                ``(thread_key, channel)``.
            store: Persisted transcripts.
            default_model: Model for threads with no override.
            default_effort: Effort for threads on that model with none of their own.
            system_prompt: System prompt for every session.
            setup: The first-chat setup, if it may still be pending.
            max_concurrent: Cap on turns running at once across threads.
            max_concurrent_members: Cap on squad members' turns running at once,
                apart from ``max_concurrent``; None leaves members under it.
            budget: Spend budget, if any.
            downgrade_model: Cheaper model used when the budget runs low.
            model_names: Tells a thread's stored model that is missing; without
                one none is.
            compactor: Compacts long transcripts, if any.
            restart_gate: Gates restarts, if any.
            soul_reader: Returns the soul text for its prompt section, if any;
                defaults to ``data/memory/Soul.md``.
            instructions_reader: Returns the instructions text for its prompt
                section, if any; defaults to ``data/memory/Instructions.md``.
            skills_reader: Returns the skills index for its ``<skills>``
                section, if any.
            hooks: Hook registry run around turns, if any.
            hooks_timeout_seconds: Time limit for each hook.
            on_turn_end: Run after every session turn (see ``Session``).
            files: Per-thread ``Settings.yaml`` store; default is the standard one.
            tool_sets: What each session is offered and may reach; default is the
                built-in groups over ``files``.
            audience: Tells whether a thread's surface is the owner's; None
                treats every thread as the owner's.
            phone: The owner's iMessage thread, which other sessions are told
                to reach the phone through, if there is one.
        """
        self._provider = provider
        self._tools_factory = tools_factory
        self._store = store
        self.defaults = ModelDefaults(
            {FIRST_PROFILE: ProfileSpec(default_model, default_effort)},
            FIRST_PROFILE,
            downgrade_model,
            model_names or ModelNames(),
        )
        self._system_prompt = system_prompt
        self.setup = setup or FirstSetup()
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._member_semaphore: asyncio.Semaphore | None = None
        if max_concurrent_members is not None:
            self.set_member_cap(max_concurrent_members)
        self._budget = budget
        self._compactor = compactor
        self._restart_gate = restart_gate
        self._soul_reader = soul_reader
        self._instructions_reader = instructions_reader
        self._skills_reader = skills_reader
        self._hooks = hooks
        self._hooks_timeout_seconds = hooks_timeout_seconds
        self._on_turn_end = on_turn_end
        self._files = files or SessionFiles()
        self.tool_sets = tool_sets or ToolSets(self._files)
        self._audience: Audience = audience or (lambda _channel, _thread: True)
        self._phone = phone
        self._sessions: dict[str, Session] = {}
        # Per-thread MCP visibility; McpManager fills its name sets.
        self.mcp = McpGlobs(self._files)
        self._create_lock = asyncio.Lock()
        # When each chat deleted by this process was last deleted (monotonic).
        self._deleted_at: dict[str, float] = {}
        self._on_wipe: list[Callable[[str], None]] = [self.setup.wiped]
        self._on_clear: list[Callable[[str], None]] = []
        self._on_delete: list[Callable[[str], None]] = []
        self._on_schedules_ended: list[
            Callable[[str, list[ScheduleRow]], Awaitable[None]]
        ] = []
        self._on_new: Callable[[str], None] = lambda thread_key: None
        self._squads: SquadLink = NoSquads()
        self._on_activity: Callable[[str], None] = lambda thread_key: None
        self._on_busy: list[Callable[[str], None]] = []
        self._on_tuned: list[Callable[[], None]] = []
        self._on_mail_drained: Callable[[str], None] = lambda thread_key: None
        self._on_listing: Callable[[], None] = lambda: None

    def deleted_since(self, thread_key: str, taken: float) -> bool:
        """Tell whether a chat was deleted after something meant for it was taken.

        Args:
            thread_key: The chat.
            taken: When chief got hold of it (``Message.taken``).
        """
        return self._deleted_at.get(thread_key, -inf) >= taken

    async def removed(self, thread_key: str) -> bool:
        """Tell whether a chat was deleted and no new one has its name.

        Args:
            thread_key: The chat.
        """
        deleted = thread_key in self._deleted_at
        return deleted and await self._store.channel(thread_key) is None

    def _refuse_deleted(self, thread_key: str, taken: float) -> None:
        if self.deleted_since(thread_key, taken):
            raise ChatDeletedError(thread_key)

    async def get_or_create(
        self, thread_key: str, channel: str, *, taken: float | None = None
    ) -> Session:
        """Return the live session for a thread, resuming history from disk.

        Args:
            thread_key: The chat; it is made if it has no row.
            channel: The chat's channel.
            taken: When chief got hold of what the session is wanted for; this
                call, if not given.

        Returns:
            The session.

        Raises:
            ChatDeletedError: If the chat was deleted since ``taken``; none is made.
        """
        # Taken before any wait, so a delete under way is seen.
        taken = time.monotonic() if taken is None else taken
        self._refuse_deleted(thread_key, taken)
        if session := self._sessions.get(thread_key):
            return session
        async with self._create_lock:
            # Again: the delete may have run while this waited for the lock.
            self._refuse_deleted(thread_key, taken)
            if session := self._sessions.get(thread_key):
                return session
            await self._register(thread_key, channel)
            return await self._build(thread_key, channel)

    async def existing(self, thread_key: str) -> Session | None:
        """Return the session of a chat there is, resuming it; never makes a chat.

        Args:
            thread_key: The chat.

        Returns:
            The session, or None for a thread with no row.
        """
        # Under the lock a delete holds, so a chat can't come back as it goes.
        async with self._create_lock:
            if session := self._sessions.get(thread_key):
                return session
            channel = await self._store.channel(thread_key)
            return None if channel is None else await self._build(thread_key, channel)

    async def _build(self, thread_key: str, channel: str) -> Session:
        """Build and cache a registered thread's session, under the lock."""
        history = await self._repair_interrupted(
            thread_key, await self._store.load(thread_key)
        )
        override = self._files.model(thread_key)
        origin = await self._store.channel(thread_key)
        # Before tools_factory: its MCP filter reads these live.
        self.mcp.load(thread_key)
        owner_only = self._audience(origin or channel, thread_key)
        session = Session(
            thread_key=thread_key,
            provider=self._provider,
            tools=self._tools_factory(thread_key, origin or channel),
            store=self._store,
            model=override,
            profile=self._files.profile(thread_key),
            defaults=self.defaults,
            settings_problem=partial(self._files.take_problem, thread_key),
            clear_effort=partial(self._files.set, thread_key, "effort", None),
            system_prompt=self._system_prompt,
            setup_note=partial(self._setup_note, thread_key, origin or channel),
            history=history,
            turn_semaphore=self._semaphore,
            member_slot=partial(self._member_slot, thread_key),
            budget=self._budget,
            compactor=self._compactor,
            limit_reader=partial(self._files.autocompact, thread_key),
            restart_gate=self._restart_gate,
            origin_channel=origin,
            owner_only=owner_only,
            soul_reader=self._soul_reader,
            instructions_reader=self._instructions_reader,
            skills_reader=self._skills_reader,
            session_instructions_reader=partial(self._files.instructions, thread_key),
            session_instructions_path=str(self._files.instructions_path(thread_key)),
            standing_reader=partial(self._standing, thread_key, origin or channel),
            squad_instructions_reader=partial(self._squad_instructions, thread_key),
            # Through self: the squad service is attached later.
            tasks_reader=lambda: self._squads.open_tasks(thread_key),
            mail_messages=lambda rows: self._squads.mail_messages(thread_key, rows),
            stop_text=lambda: self._squads.stop_text(thread_key),
            # Through self: the page's callback is attached after boot.
            on_activity=lambda: self._on_activity(thread_key),
            on_busy=lambda: self._busy_changed(thread_key),
            on_mail_drained=lambda: self._on_mail_drained(thread_key),
            charged_to=partial(self.charged_to, thread_key),
            hooks=self._hooks,
            hooks_timeout_seconds=self._hooks_timeout_seconds,
            effort=self._files.effort(thread_key),
            on_turn_end=self._on_turn_end,
            reply=(
                TEXT_REPLY
                if only_text_owner(origin, thread_key, self._audience)
                else None
            ),
        )
        self._sessions[thread_key] = session
        return session

    def peek(self, thread_key: str) -> Session | None:
        """Return the cached live session for a thread, never creating one.

        Lets a read-only caller (the web history-tool route) check ``.busy``
        without spinning up a session it isn't otherwise touching.

        Args:
            thread_key: Thread to look up.

        Returns:
            The session, or None when none is cached.
        """
        return self._sessions.get(thread_key)

    def in_turn(self, thread_key: str) -> bool:
        """Whether a live session holds its turn, or has an outcome queued to run one.

        Args:
            thread_key: Thread to look up.
        """
        session = self.peek(thread_key)
        return session is not None and (session.busy or session.outcome_queued)

    async def has_unread_mail(self, thread_key: str) -> bool:
        """Report whether a thread has unread mail, or a post that is to wake it.

        Args:
            thread_key: Thread to look up.
        """
        return await self._store.owes_wake(thread_key)

    async def _repair_interrupted(
        self, thread_key: str, history: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Fill an error result in for each tool call a crash left unanswered."""
        # Only runs at session creation, so it can't mistake a live in-flight
        # call for one `Session._live_append` left orphaned.
        missing = unanswered_calls(history)
        if not missing:
            return history
        repairs = [
            tool_message(call.get("id"), f"{INTERRUPTED_RESULT} (process restarted)")
            for call in missing
        ]
        await self._store.append(thread_key, repairs)
        return [*history, *repairs]

    async def _register(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
        limits: dict[str, object] | None = None,
    ) -> bool:
        """Make a thread's row if it has none, and seed it; True when new."""
        # The caller holds ``_create_lock``, so a second make can't reset the first's.
        if await self._store.channel(thread_key) is None:
            # Before the row: a failed write makes no chat, and the next try retries.
            self._files.reset(thread_key, limits or {})
        created = await self._store.ensure_session(thread_key, channel, stream_policy)
        if created:
            self._seed_session(thread_key, channel)
        return created

    def _seed_session(self, thread_key: str, channel: str) -> None:
        """Announce a new thread and create its Instructions.md.

        That is the template for iMessage, else empty. An empty file is left out of
        the prompt, so this only gives the agent a file it can edit.
        """
        # Not when the old chat is deleted: whatever it still has running must keep
        # its hide list.
        self.mcp.forget(thread_key)
        self._on_new(thread_key)
        if channel != IMESSAGE_CHANNEL:
            self._files.seed_instructions(thread_key, "")
            return
        template = code_dir() / IMESSAGE_TEMPLATE
        try:
            text = template.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            logger.warning(
                "could not read the iMessage template %s; %s is not seeded",
                template,
                thread_key,
                exc_info=True,
            )
            return
        self._files.seed_instructions(thread_key, text)

    async def create(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
        limits: dict[str, object] | None = None,
    ) -> bool:
        """Register a thread without a live session (a monitor can wake it).

        A new thread keeps nothing from files already in its folder. A new iMessage
        thread's ``Instructions.md`` is seeded from the shipped template when its
        row is created.

        Args:
            thread_key: Thread to register.
            channel: Channel the thread belongs to.
            stream_policy: Seeds the override at creation, or updates an
                existing thread's.
            limits: A new thread's first settings, shaped as
                :meth:`SessionFiles.limits_of` gives them.

        Returns:
            True only when a new row was made.

        Raises:
            OSError: If a new thread's files cannot be replaced; nothing is made.
        """
        async with self._create_lock:
            created = await self._register(thread_key, channel, stream_policy, limits)
        if not created and stream_policy is not None:
            await self._store.set_stream_policy(thread_key, stream_policy)
        return created

    async def stream_policy(self, thread_key: str) -> dict[str, Any] | None:
        """Return a thread's stored stream policy override, or None."""
        return await self._store.stream_policy(thread_key)

    async def channel(self, thread_key: str) -> str | None:
        """Return a thread's origin channel, or None for an unknown thread."""
        return await self._store.channel(thread_key)

    async def channels(self) -> dict[str, str]:
        """Map every stored thread's key to its origin channel."""
        return await self._store.channels()

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List every thread still in use, with its model override and sidebar pin.

        Finished temporary sessions are left out; ``store.list_sessions`` has them.
        """
        finished = await self._squads.finished()
        rows = [
            row
            for row in await self._store.list_sessions()
            if row["thread"] not in finished
        ]
        for row in rows:
            thread = row["thread"]
            row["model"] = self.defaults.own(self._files.model(thread), thread)
            row["pinned"] = self._files.pinned(row["thread"])
        return rows

    async def set_pinned(self, thread_key: str, pinned: bool) -> bool:
        """Pin or unpin a thread in the web sidebar; nothing about its runs changes.

        Args:
            thread_key: Thread to pin or unpin.
            pinned: Whether it stays at the top.

        Returns:
            False for an unknown thread, which is left alone.
        """
        if await self._store.channel(thread_key) is None:
            return False
        self._files.set(thread_key, "pinned", pinned or None)
        return True

    async def shielded(self, thread_key: str) -> bool:
        """Tell whether a thread is guarded: not deleted, cleared only by the owner."""
        return await self._store.shielded(thread_key)

    async def set_made_by(self, thread_key: str, creator: str) -> None:
        """Record which agent thread created a session."""
        await self._store.set_made_by(thread_key, creator)

    async def mark_owner_typed(self, thread_key: str) -> None:
        """Record that the owner typed in a session."""
        await self._store.mark_owner_typed(thread_key)

    async def made_by(self, thread_key: str) -> str | None:
        """Return the agent thread that created a session, or None."""
        return await self._store.made_by(thread_key)

    async def made_unasked(self, thread_key: str, creator: str) -> bool:
        """Tell whether this agent made a session and the owner never typed in it."""
        return await self._store.made_unasked(thread_key, creator)

    async def verified(self, thread_key: str) -> bool:
        """Tell whether the owner has verified a thread."""
        return await self._store.verified(thread_key)

    async def set_shielded(self, thread_key: str, shielded: bool) -> bool:
        """Guard or unguard a thread; for the owner's own surfaces only.

        Args:
            thread_key: Thread to guard or unguard.
            shielded: Whether it is guarded from now on.

        Returns:
            False for an unknown thread, which is left alone.

        Raises:
            VerifiedError: To unguard Main, or a verified thread, which stays
                guarded.
        """
        if not shielded and thread_key == WEB_MAIN:
            raise VerifiedError(_MAIN_PROTECTED)
        # The lock a wipe holds, so nothing just said to be guarded is then deleted.
        async with self._create_lock:
            if await self._store.channel(thread_key) is None:
                return False
            if not shielded and await self._store.verified(thread_key):
                raise VerifiedError("a verified session stays guarded")
            await self._store.set_shielded(thread_key, shielded)
        self._on_listing()
        return True

    def owner_only(self, channel: str, thread_key: str) -> bool:
        """Tell whether a thread's surface reaches only the owner."""
        return self._audience(channel, thread_key)

    def verifiable(self, channel: str, thread_key: str) -> bool:
        """Tell whether the owner may verify a thread: only on the owner's surfaces."""
        return self.owner_only(channel, thread_key)

    async def set_verified(self, thread_key: str, verified: bool) -> bool:
        """Verify or unverify a thread; verifying it guards it too.

        Args:
            thread_key: Thread to verify or unverify.
            verified: Whether the owner vouches for it from now on: its messages
                to others are the lead's.

        Returns:
            False for an unknown thread, which is left alone.

        Raises:
            VerifiedError: To unverify Main, or to verify a thread off the owner's
                own surfaces.
        """
        if not verified and thread_key == WEB_MAIN:
            raise VerifiedError(_MAIN_PROTECTED)
        async with self._create_lock:
            channel = await self._store.channel(thread_key)
            if channel is None:
                return False
            if verified and not self.verifiable(channel, thread_key):
                raise VerifiedError("only a session on your own surfaces can verify")
            if verified:
                await self._store.set_shielded(thread_key, True)
            await self._store.set_verified(thread_key, verified)
        self._on_listing()
        return True

    @property
    def default_model(self) -> str:
        """The model a thread runs on with no override — see ``set_model``."""
        return self.defaults.model

    def model_of(self, thread_key: str) -> str:
        """Return the model a chat runs on, without loading its session.

        Args:
            thread_key: The chat.
        """
        files = self._files
        return self.defaults.model_of(
            thread_key, files.profile(thread_key), files.model(thread_key)
        )

    async def pick_profile(
        self, thread_key: str, channel: str, name: str | None
    ) -> None:
        """Put a chat on a profile, dropping every value set in it.

        Args:
            thread_key: Chat to put on it.
            channel: Channel the chat belongs to.
            name: The profile, or None to follow the default one.

        Raises:
            OSError: If the chat's file can't be saved; nothing changes.
        """
        session = await self.get_or_create(thread_key, channel)
        self._files.pick_profile(thread_key, name)
        session.profile = name
        session.model_override = session.effort = None
        self.retuned()

    async def move_chats(self, old: str, new: str | None) -> None:
        """Move every chat on a profile to another one, without loading sessions.

        Args:
            old: The profile they are on.
            new: Its new name; None lets them follow the default one and drops
                the values set in them.

        Raises:
            OSError: Some chats' files couldn't be saved; the others have moved.
        """
        failed: list[str] = []
        # The lock a session is built under, so none is built on the old name.
        async with self._create_lock:
            for row in await self._store.list_sessions():
                thread = row["thread"]
                session = self._sessions.get(thread)
                if old not in (
                    self._files.profile(thread),
                    session and session.profile,
                ):
                    continue
                try:
                    if new is None:
                        self._files.pick_profile(thread, None)
                    else:
                        self._files.set(thread, "profile", new)
                except OSError as error:
                    logger.error("could not move %s off %s: %s", thread, old, error)
                    failed.append(f"{thread} ({error})")
                    continue
                if session is not None:
                    session.profile = new
                    if new is None:
                        session.model_override = session.effort = None
        self.retuned()
        if failed:
            raise OSError(", ".join(failed))

    async def set_model(self, thread_key: str, channel: str, model: str) -> None:
        """Override a thread's model on the live session and in its Settings.yaml.

        Args:
            thread_key: Thread to override.
            channel: Channel the thread belongs to.
            model: Model name to use from now on.
        """
        session = await self.get_or_create(thread_key, channel)
        self.defaults.names.choose(model, thread_key)
        self._files.set(thread_key, "model", model)
        session.model_override = model
        self.retuned()

    async def clear_model(self, thread_key: str, channel: str) -> None:
        """Drop a thread's own model, live and on disk.

        It runs on its profile's then; the profile and its other values stay.

        Args:
            thread_key: Thread to reset.
            channel: Channel the thread belongs to.
        """
        session = await self.get_or_create(thread_key, channel)
        self._files.set(thread_key, "model", None)
        session.model_override = None
        self.retuned()

    def set_profiles(
        self,
        profiles: dict[str, ProfileSpec],
        default: str,
        notices: tuple[str, ...] = (),
        *,
        keep_refused: bool = False,
    ) -> None:
        """Change the live profiles; chats on them follow at once.

        Args:
            profiles: Each profile by name (not persisted here).
            default: The name of the default one.
            notices: What was wrong with them.
            keep_refused: Whether efforts a provider refused stay refused.
        """
        self.defaults.set(profiles, default, notices, keep_refused=keep_refused)
        if self._compactor is not None:
            self._compactor.default_limit = self.defaults.spec.autocompact
        self.retuned()

    def change_default_profile(self, **changes: object) -> None:
        """Save values of the default profile in config.yaml, then make them live.

        Args:
            changes: Fields of :class:`ProfileSpec`.

        Raises:
            ConfigError: If config.yaml would not load; nothing changed.
            OSError: The write failed.
        """
        name, notices = self.defaults.default, self.defaults.notices
        spec = replace(self.defaults.spec, **changes)  # type: ignore[arg-type]
        save_default_profile(name, spec, tuple(changes))
        self.set_profiles(
            {**self.defaults.profiles, name: spec},
            name,
            notices,
            # Only setting the effort again is a reason to try a refused one.
            keep_refused="effort" not in changes,
        )

    def make_default_profile(self, name: str) -> None:
        """Save which profile is the default one in config.yaml, then make it so.

        Args:
            name: A profile there is.

        Raises:
            ConfigError: If config.yaml would not load; nothing changed.
            OSError: The write failed.
        """
        save_default_profile(name, self.defaults.profiles[name], ())
        self.set_profiles(
            self.defaults.profiles, name, self.defaults.notices, keep_refused=True
        )

    async def set_autocompact(
        self,
        thread_key: str,
        channel: str,
        limit: int | float | None,
        *,
        taken: float | None = None,
    ) -> None:
        """Set or clear a chat's own compaction limit, live and in its Settings.yaml.

        Args:
            thread_key: Chat to set it on.
            channel: Channel the chat belongs to.
            limit: Tokens (an int) or a share of the window (a float), or None to
                follow the default.
            taken: See :meth:`get_or_create`.
        """
        await self.get_or_create(thread_key, channel, taken=taken)
        self._files.set(thread_key, "autocompact", limit)
        self.retuned()

    @property
    def compactor(self) -> Compactor | None:
        """What shortens the chats and holds the default limit, if anything does."""
        return self._compactor

    def set_member_cap(self, max_concurrent_members: int) -> None:
        """Change how many squad members' turns run at once.

        Turns already running keep their slot, so it can be passed until they end.

        Args:
            max_concurrent_members: The cap.
        """
        self._member_semaphore = asyncio.Semaphore(max_concurrent_members)

    async def set_effort(
        self, thread_key: str, channel: str, effort: str | None
    ) -> None:
        """Set or clear a thread's reasoning effort, live and in its Settings.yaml.

        Args:
            thread_key: Thread to set it on.
            channel: Channel the thread belongs to.
            effort: The level its calls ask for from now on; None returns the
                thread to the default.
        """
        session = await self.get_or_create(thread_key, channel)
        self._files.set(thread_key, "effort", effort)
        session.effort = effort
        self.retuned()

    async def compact(self, thread_key: str, focus: str | None = None) -> CompactResult:
        """Force-compact one thread now (``/compact`` and idle compaction).

        Args:
            thread_key: Thread to compact.
            focus: What the note should concentrate on, if given.

        Returns:
            How it ended; an unknown thread is a failure.
        """
        # Compact the live session so in-memory history folds too; a store-only
        # compaction is clobbered by the session's next commit.
        if (session := await self.existing(thread_key)) is None:
            return CompactResult("failed", f"no such thread: {thread_key}")
        return await session.compact(focus)

    def set_on_wipe(self, callback: Callable[[str], None]) -> None:
        """Add a callback run after each successful clear or delete.

        Late-bound because its users (the subagent pool, monitors) are built
        after the manager.

        Args:
            callback: Called with the wiped thread key.
        """
        self._on_wipe.append(callback)

    def set_on_clear(self, callback: Callable[[str], None]) -> None:
        """Add a callback run after each successful clear, not a delete.

        A cleared chat keeps its row, so its users re-check it rather than forget it.

        Args:
            callback: Called with the cleared thread key.
        """
        self._on_clear.append(callback)

    def set_on_delete(self, callback: Callable[[str], None]) -> None:
        """Add a callback run after each successful delete, not a clear.

        A deleted chat is gone, so whatever waits on it (its open approval cards)
        is dropped rather than answered.

        Args:
            callback: Called with the deleted thread key.
        """
        self._on_delete.append(callback)

    def set_on_schedules_ended(
        self, callback: Callable[[str, list[ScheduleRow]], Awaitable[None]]
    ) -> None:
        """Add a callback awaited after each delete with the schedules it ended.

        Async because telling a schedule's maker is a write. It runs after the
        sync delete listeners, and stops the commands that ended.

        Args:
            callback: Called with the deleted thread key and the schedules that ended.
        """
        self._on_schedules_ended.append(callback)

    def set_on_new(self, callback: Callable[[str], None]) -> None:
        """Set the callback run when a thread's row is made, before its first turn.

        Args:
            callback: Called with the new thread key.
        """
        self._on_new = callback

    def set_on_activity(self, callback: Callable[[str], None]) -> None:
        """Set the callback run when a session's turn or tool call moves on.

        That is each start and end, and each time a turn has read mail.

        Late-bound like :meth:`set_on_wipe`: the squad page is built after the
        manager, and sessions made before this call read it at each event.

        Args:
            callback: Called with the thread key of the session that changed.
        """
        self._on_activity = callback

    def busy_threads(self) -> frozenset[str]:
        """Return the keys of the live sessions holding their turn lock now."""
        return frozenset(key for key, s in self._sessions.items() if s.busy)

    def set_on_busy(self, callback: Callable[[str], None]) -> None:
        """Add a callback run when a session takes or lets go of its turn lock.

        Late-bound like :meth:`set_on_activity`; sessions made before this call
        read it at each change.

        Args:
            callback: Called with the thread key of the session whose lock changed.
        """
        self._on_busy.append(callback)

    def _busy_changed(self, thread_key: str) -> None:
        for callback in self._on_busy:
            callback(thread_key)

    def set_on_tuned(self, callback: Callable[[], None]) -> None:
        """Add a callback run when what chats run on may have changed.

        That is a chat's or the default model, effort or compaction limit.

        Args:
            callback: Takes nothing; it reads what it shows again.
        """
        self._on_tuned.append(callback)

    def retuned(self) -> None:
        """Tell the :meth:`set_on_tuned` callbacks."""
        for callback in self._on_tuned:
            callback()

    def set_on_mail_drained(self, callback: Callable[[str], None]) -> None:
        """Set the callback run each time a turn has read all of its unread mail.

        Late-bound like :meth:`set_on_activity`.

        Args:
            callback: Called with the thread key of the session that read it.
        """
        self._on_mail_drained = callback

    def set_on_listing(self, callback: Callable[[], None]) -> None:
        """Set the callback run when the session list changes: a new one, a guard.

        Late-bound like the rest.

        Args:
            callback: Has every open page read the list again.
        """
        self._on_listing = callback

    def announce_created(self) -> None:
        """Say a new thread is set up; ``create`` cannot, its model is not set yet."""
        self._on_listing()

    def set_squads(self, squads: SquadLink) -> None:
        """Attach the squad service, which is built after the manager.

        Args:
            squads: Guards deletes and writes each squad session's prompt block.
        """
        self._squads = squads

    @property
    def squads(self) -> SquadLink:
        """The squad rules; read per use, as the service is attached late."""
        return self._squads

    @property
    def files(self) -> SessionFiles:
        """The per-chat settings store; shared, so a bad file is reported once."""
        return self._files

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        return await self._squads.grouped()

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not."""
        return await self._squads.is_member(thread_key)

    async def _standing(self, thread_key: str, channel: str) -> str:
        """Say how a thread reaches the owner now, then what its squad is."""
        proxies = await self._squads.proxies()
        phone = self._phone
        if phone is not None and await self._store.channel(phone) is None:
            phone = None  # deleted since boot made it, so send_msg would refuse it
        reach = reach_text(
            channel,
            owner_only=self._audience(channel, thread_key),
            member=await self.is_member(thread_key),
            proxied=thread_key in proxies,
            is_proxy=thread_key in proxies.values(),
            phone=phone,
            # With members talk off the squad has no group chat to explain.
            in_squad=thread_key in await self.grouped()
            and not self._squads.isolated(thread_key),
        )
        squad = await self._squads.block(thread_key)
        return "\n\n".join(filter(None, (reach, squad)))

    async def _setup_note(self, thread_key: str, channel: str) -> str:
        """Give the setup text for a message the owner wrote, where it applies."""
        if not self._audience(channel, thread_key):
            return ""
        if await self.is_member(thread_key) or not self.setup.wrote(thread_key):
            return ""
        return ONBOARDING_SUFFIX

    async def _squad_instructions(self, thread_key: str) -> str:
        """Read the squad's Instructions.md a thread's prompt carries, if it has one."""
        path = await self._squads.instructions_file(thread_key)
        return "" if path is None else self._files.instructions(thread_key, path)

    async def _member_slot(self, thread_key: str) -> asyncio.Semaphore | None:
        """The cap a member's turns run under; None for any other thread."""
        if self._member_semaphore is None or not await self.is_member(thread_key):
            return None
        return self._member_semaphore

    async def stopped(self, thread_key: str) -> bool:
        """Whether a thread takes no model call (see ``SquadLink.stop_text``)."""
        return await self._squads.stop_text(thread_key) is not None

    async def charged_to(
        self, thread_key: str, woken_by: WokenBy = frozenset()
    ) -> str | None:
        """The squad a model call by a thread is charged to (see ``SquadLink``)."""
        return await self._squads.charged_to(thread_key, woken_by)

    async def refresh(self, thread_key: str) -> bool:
        """Wipe a thread for a fresh schedule, unless a stopped squad holds it.

        Args:
            thread_key: Thread to refresh.

        Returns:
            False when held (stopped or mid-turn), else True once wiped.

        Raises:
            ShieldedError: If it is guarded.
        """
        if await self.stopped(thread_key):
            return False
        return await self.clear(thread_key, actor="schedule")

    # ``actor`` defaults to one that may not wipe a guarded thread, so a caller
    # that forgets it is refused rather than let through.
    async def clear(self, thread_key: str, *, actor: Actor = "agent") -> bool:
        """Wipe a thread's transcript, keeping its row.

        Args:
            thread_key: Thread to clear.
            actor: Who asks for it.

        Returns:
            False when refused mid-turn (see
            :func:`chief.agent.wipe.wipe_thread`), else True.

        Raises:
            ShieldedError: If it is guarded and ``actor`` is not the owner.
        """
        cleared = await self._wipe(
            thread_key, self._store.clear, despite_guard=actor == "owner"
        )
        if cleared:
            for callback in self._on_clear:
                callback(thread_key)
        if cleared and (session := self._sessions.get(thread_key)):
            # A hand edit to the settings file applies from a clear on.
            session.model_override = self._files.model(thread_key)
            session.profile = self._files.profile(thread_key)
            session.effort = self._files.effort(thread_key)
            self.mcp.load(thread_key)
        return cleared

    async def delete(
        self,
        thread_key: str,
        *,
        keep_commands: bool = False,
        ended: list[ScheduleRow] | None = None,
        shown: Sequence[str] | None = None,
    ) -> bool:
        """Delete a thread entirely.

        Args:
            thread_key: Thread to delete.
            keep_commands: Leave its own commands running; its wakes end either way.
            ended: Filled with the schedules this delete ends, if given.
            shown: The ids of its schedules that were listed when the delete was
                asked for (:class:`ScheduleNotes`), if they were.

        Returns:
            False when refused mid-turn (see ``wipe_thread``), else True.

        Raises:
            DeleteRefusedError: If it is Main, or leads a squad that still has members.
            ShieldedError: If it is guarded, whoever asks.
            SchedulesChangedError: If its schedules are no longer the ones ``shown``.
        """
        if not deletable(thread_key):
            raise DeleteRefusedError(MAIN_STAYS)
        gone: list[ScheduleRow] = [] if ended is None else ended

        async def erase(key: str) -> None:
            gone.extend(
                await self._store.delete_session(
                    key, keep_commands=keep_commands, shown=shown
                )
            )
            # Still under the wipe's locks, so whatever waits on either sees it.
            self._deleted_at[key] = time.monotonic()
            if session := self._sessions.pop(key, None):
                session.retire()

        async with self._squads.deleting(thread_key):
            deleted = await self._wipe(thread_key, erase)
            if deleted:
                # A recreated thread must not inherit the old override.
                self._files.remove(thread_key)
                for callback in self._on_delete:
                    callback(thread_key)
                for listener in self._on_schedules_ended:
                    await listener(thread_key, gone)
            return deleted

    async def schedule_notes(
        self, thread_keys: Iterable[str], *, commands: str = "scheduled commands"
    ) -> ScheduleNotes:
        """Name the schedules that deleting these chats would end, by kind.

        Main and guarded chats are never deleted, so they name nothing.

        Args:
            thread_keys: The chats a delete would take.
            commands: How the commands are named in their header.

        Returns:
            The schedules that wake the chats, and their commands: one block per chat
            that has any, each capped by :func:`schedules_block`. The ids name
            all.
        """
        wakes: list[str] = []
        runs: list[str] = []
        ids: dict[str, list[str]] = {}
        for thread_key in thread_keys:
            if not deletable(thread_key) or await self.shielded(thread_key):
                continue
            if rows := await self._store.schedules_of(thread_key):
                ids[thread_key] = [str(row.id) for row in rows]
            if woken := [row for row in rows if not row.command]:
                wakes.append(
                    schedules_block(f"{thread_key}'s schedules end with it:", woken)
                )
            if ran := [row for row in rows if row.command]:
                runs.append(schedules_block(f"{thread_key}'s {commands}:", ran))
        return ScheduleNotes("\n".join(wakes), "\n".join(runs), ids)

    async def ending_note(
        self, thread_keys: Iterable[str], *, keep_commands: bool = False
    ) -> ScheduleNotes:
        """Name the schedules that deleting these chats would end or keep.

        Args:
            thread_keys: The chats a delete would take.
            keep_commands: Whether the commands stay rather than end.

        Returns:
            :meth:`schedule_notes`, saying of the commands which it is.
        """
        commands = (
            "scheduled commands stay"
            if keep_commands
            else "scheduled commands end with it"
        )
        return await self.schedule_notes(thread_keys, commands=commands)

    async def _wipe(
        self, thread_key: str, op: StoreWipe, *, despite_guard: bool = False
    ) -> bool:
        # A session created mid-wipe would load the rows being wiped.
        async with self._create_lock:
            if not despite_guard and await self._store.shielded(thread_key):
                raise ShieldedError(thread_key)
            wiped = await wipe_thread(self._sessions, thread_key, op)
        if wiped:
            for callback in self._on_wipe:
                callback(thread_key)
        return wiped
