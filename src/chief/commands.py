"""Owner slash commands: a deterministic escape hatch on every adapter.

Parsed before agent dispatch, so they work even when a session is wedged or
burning money. No model call is ever involved.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping, Set
from dataclasses import replace

from chief.adapters.base import OWNER, Message
from chief.agent.manager import SessionManager
from chief.agent.session import Session
from chief.config import AliasSpec
from chief.cron.service import CronService
from chief.idle_commands import IdleCompactCommand
from chief.model_settings import ModelSettings
from chief.monitors.service import MonitorService
from chief.persistence.store import MessageStore
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT
from chief.prune_command import prune
from chief.skills import SkillLibrary
from chief.subagents.pool import SubagentPool
from chief.verbs import UsageError, split_words

logger = logging.getLogger(__name__)

NOTHING_TO_STOP = "nothing is running here"

_EFFORT_SOURCES = {
    "chat": "this thread",
    "profile": "from its profile",
    "default": "follows the default",
}
_PROFILES_HELP = (
    "A model profile names a model, an effort and a compaction limit. "
    "/model <profile or model> picks for this chat; /effort and /autocompact change "
    "this chat only; /model-global <profile or model>, /effort-global and "
    "/autocompact default change the default profile."
)

CommandHandler = Callable[[str, Message], Awaitable[str]]


class CommandSet:
    """The built-in owner commands; packages can register more."""

    def __init__(
        self,
        manager: SessionManager,
        monitors: MonitorService,
        cron: CronService,
        store: MessageStore,
        skills: SkillLibrary | None = None,
        model_aliases: Set[str] = frozenset(),
        pool: SubagentPool | None = None,
        alias_settings: Mapping[str, AliasSpec] | None = None,
        idle: IdleCompactCommand | None = None,
    ) -> None:
        """Create the command set with its built-ins registered.

        Args:
            manager: Session manager the thread commands act on.
            monitors: Source for ``/monitors``.
            cron: Source for ``/schedules``.
            store: Message store, used to find buffers to prune.
            skills: Library whose skills double as commands.
            model_aliases: Aliases ``/model`` accepts besides full model names.
            pool: Subagent pool; ``/tasks`` and ``/cancel`` exist only with it.
            alias_settings: Each model's live alias settings, which ``/effort``
                reports (the sampling policy keeps them current).
            idle: Runs ``/idle-compact``; the command exists only with it.
        """
        self._manager = manager
        self._monitors = monitors
        self._cron = cron
        self._store = store
        self._skills = skills
        self._model_aliases = model_aliases
        self._pool = pool
        self.models = ModelSettings(
            manager, model_aliases, {} if alias_settings is None else alias_settings
        )
        self._commands: dict[str, CommandHandler] = {
            "help": self._help,
            "monitors": self._list_monitors,
            "schedules": self._list_schedules,
            "model": self._model,
            "model-global": self._model_global,
            "effort": self._effort,
            "effort-global": self._effort_global,
            "clear": self._clear,
            "prune": self._prune,
            "compact": self._compact,
            "context": self._context,
            "stop": self._stop,
        }
        if pool is not None:
            self._commands["tasks"] = self._tasks
            self._commands["cancel"] = self._cancel
        if idle is not None:
            self._commands["idle-compact"] = idle.handle

    def register(self, name: str, handler: CommandHandler) -> None:
        """Add a command, replacing any of the same name.

        Args:
            name: Command name, without the leading slash.
            handler: Async callable taking the argument text and the message.
        """
        self._commands[name] = handler

    def register_package(
        self, package: str, name: str, handler: CommandHandler
    ) -> bool:
        """Add a package's command unless the name is already taken.

        A package must never shadow a built-in (or another package's) command,
        so a clash is refused and logged rather than replacing it. The chat it is
        sent in is made before it runs.

        Args:
            package: The contributing package, for the log line.
            name: Command name, without the leading slash.
            handler: Async callable taking the argument text and the message.

        Returns:
            Whether the command was added.
        """
        if name in self._commands:
            logger.error(
                "package %r: command /%s already exists; skipped", package, name
            )
            return False

        async def in_made_chat(args: str, message: Message) -> str:
            # It may save a setting for this chat, and a chat made later would start
            # with empty files.
            await self._manager.create(message.thread_key, message.channel)
            return await handler(args, message)

        self._commands[name] = in_made_chat
        return True

    def palette(self) -> list[str]:
        """List every invocable name as ``/name``, built-ins plus loadable skills.

        Skills are live-scanned, so newly installed ones show up without a
        restart.

        Returns:
            The sorted names, for the web UI's completion menu.
        """
        names = set(self._commands)
        if self._skills is not None:
            names.update(skill.name for skill in self._skills.scan())
        return sorted(f"/{name}" for name in names)

    async def run(self, message: Message) -> str | Message | None:
        """Handle a "/command args" message.

        Args:
            message: The inbound message.

        Returns:
            A string to answer deterministically, a rewritten Message to run as
            a turn (/skill-name invocation), or None when the text isn't a
            command at all.
        """
        if not message.text.startswith("/"):
            return None
        name, _, args = message.text[1:].partition(" ")
        handler = self._commands.get(name)
        if handler is not None:
            return await handler(args.strip(), message)
        if self._skills is not None and (skill := self._skills.get(name)) is not None:
            text = (
                f"[skill invoked: /{name}]\n\n{skill.body()}\n\n"
                f"Arguments: {args.strip() or '(none)'}"
            )
            return replace(message, text=text)
        return f"unknown command /{name} — try /help"

    async def _help(self, args: str, message: Message) -> str:
        names = ", ".join(f"/{n}" for n in sorted(self._commands))
        return f"commands: {names}\n{_PROFILES_HELP}"

    async def _list_monitors(self, args: str, message: Message) -> str:
        rows = await self._monitors.list_monitors()
        if not rows:
            return "no monitors"
        return "\n".join(f"#{r.id} [{r.watch_channel}] {r.description}" for r in rows)

    async def _list_schedules(self, args: str, message: Message) -> str:
        rows = await self._cron.list_enabled()
        if not rows:
            return "no schedules"
        return "\n".join(f"#{r.id} [{r.spec}] {r.description}" for r in rows)

    async def _tasks(self, args: str, message: Message) -> str:
        """Describe every running subagent, across all parents."""
        return self._pool.describe() if self._pool else "no subagents"

    async def _cancel(self, args: str, message: Message) -> str:
        """Kill one subagent by id; its parent is told it was cancelled."""
        if self._pool is None or not await self._pool.cancel(args, by="owner"):
            return f"no running subagent {args}"
        return f"cancelled {args}"

    async def _stop(self, args: str, message: Message) -> str:
        """Stop THIS thread's running turn; owner only.

        Answers nothing on success: the stopped turn says it was stopped.
        """
        if message.sender != OWNER:
            return "error: only the owner can /stop a turn."
        session = self._manager.peek(message.thread_key)
        if session is not None and await session.stop_turn():
            return ""
        return NOTHING_TO_STOP

    async def _clear(self, args: str, message: Message) -> str:
        """Wipe THIS thread's transcript and reset its live session; owner only."""
        if message.sender != OWNER:
            return "error: only the owner can /clear a thread."
        cleared = await self._manager.clear(message.thread_key, actor="owner")
        if not cleared:
            return "a turn is still running here; /clear again once it finishes"
        return "cleared this thread's history"

    async def _prune(self, args: str, message: Message) -> str:
        try:
            words = split_words(args)
        except UsageError as error:
            return f"error: {error}"
        if words not in ([], ["--keep-commands"]):
            return "error: usage: /prune [--keep-commands]"
        return await prune(self._manager, keep_commands=words == ["--keep-commands"])

    async def _compact(self, args: str, message: Message) -> str:
        """Force-compact a thread now, bypassing the size threshold.

        ``/compact [focus]`` acts on THIS thread, the text steering what the
        note keeps. ``/compact thread=<key> [focus]`` names another thread —
        how the nightly ``chief compact <handle>`` job, arriving on a ``cli:``
        socket thread, aims at the owner's iMessage thread.
        """
        thread, focus = message.thread_key, args
        first, _, rest = args.partition(" ")
        if first.startswith("thread="):
            thread, focus = first.removeprefix("thread="), rest.strip()
        return (await self._manager.compact(thread, focus or None)).message

    async def _context(self, args: str, message: Message) -> str:
        """Show how full THIS thread's context is against the compaction mark."""
        session = await self._manager.get_or_create(message.thread_key, message.channel)
        return await session.context()

    async def _model(self, args: str, message: Message) -> str:
        """Show, or pick a profile or a model for THIS thread."""
        tk, channel = message.thread_key, message.channel
        session = await self._manager.get_or_create(tk, channel)
        defaults = self._manager.defaults
        if not args:
            return f"model: {session.model} ({self._model_source(session)})"
        if args == DEFAULT:
            if (profile := session.profile) is None:
                await self._manager.clear_model(tk, channel)
                return (
                    f"model reset to default ({self._manager.default_model}) "
                    "for this thread"
                )
            await self._manager.pick_profile(tk, channel, None)
            return (
                f"this thread left the profile {profile}, and what was set here, "
                f"for the default ({self._manager.default_model})"
            )
        if args in defaults.profiles:
            await self._manager.pick_profile(tk, channel, args)
            return f"this thread is on the profile {args} ({session.model})"
        try:
            name = validate_model_name(
                args,
                aliases=self._model_aliases,
                default_model=self._manager.default_model,
            )
        except UnknownModelError as exc:
            return f"error: {exc}"
        await self._manager.set_model(tk, channel, name)
        return f"model set to {name} for this thread"

    def _model_source(self, session: Session) -> str:
        """Say why a chat runs on its model."""
        defaults, stored = self._manager.defaults, session.model_override
        profile = session.profile
        gone = profile is not None and profile not in defaults.profiles
        parts = []
        if stored and defaults.own(stored, session.thread_key) is not None:
            parts.append("this thread")
        elif stored:
            parts.append(f"default, until {stored} is set up again")
        if gone:
            parts.append(f"default, until the profile {profile} is set up again")
        elif profile:
            parts.append(f"profile {profile}")
        own = stored and defaults.own(stored, session.thread_key)
        if not own and (lost := defaults.lost_model(profile)):
            parts.append(f"default model, until {lost} is set up again")
        return ", ".join(parts) or "default"

    async def _model_global(self, args: str, message: Message) -> str:
        """Change the default profile or its model; owner only."""
        if not args:
            return f"default model: {self._manager.default_model}"
        if message.sender != OWNER:
            return "error: only the owner can use /model-global."
        profile = args in self._manager.defaults.profiles
        error, warning = await self.models.save_model(args)
        if error is not None:
            return f"error: {error}"
        pinned = sorted(
            (row["thread"], row["model"])
            for row in await self._manager.list_sessions()
            if row["model"]
        )
        head = f"default model set to {self._manager.default_model}"
        if profile:
            head = f"default profile set to {args} ({self._manager.default_model})"
        head += f".{warning}" if warning else ""
        if not pinned:
            return f"{head}\nall sessions follow the default"
        lines = "\n".join(f"- {thread}: {model}" for thread, model in pinned)
        return f"{head}\non their own model:\n{lines}"

    async def _effort(self, args: str, message: Message) -> str:
        """Show or set THIS thread's reasoning effort.

        ``off`` sends none for this thread; ``default`` clears its level.
        """
        tk, channel = message.thread_key, message.channel
        session = await self._manager.get_or_create(tk, channel)
        unsent = self._unsent(session.model)
        if args == DEFAULT:
            await self._manager.set_effort(tk, channel, None)
        elif args:
            await self._manager.set_effort(tk, channel, args)
            reply = f"effort set to {args} for this thread"
            if unsent:
                reply += f" — it applies after switching models: {unsent}"
            return reply
        level, source = self.models.effort(
            session.effort, session.model, session.profile
        )
        line = f"effort: {level} ({_EFFORT_SOURCES.get(source, source)})"
        return f"{line} — not sent: {unsent}" if unsent else line

    async def _effort_global(self, args: str, message: Message) -> str:
        """Show, set or clear the default profile's effort; owner only."""
        if message.sender != OWNER:
            return "error: only the owner can use /effort-global."
        if args and (error := self.models.save_effort(args)) is not None:
            return f"error: {error}"
        model, level = self._manager.default_model, self._manager.defaults.effort
        if level is None:
            now, source = self.models.effort(None, model)
            head = "cleared" if args else "not set"
            line = f"default effort {head}; {model} runs on {now} ({source})"
        elif args:
            line = f"default effort set to {level} for {model}"
        else:
            line = f"default effort: {level}, for {model}"
        if unsent := self._unsent(model):
            line += f" — not sent: {unsent}"
        if level is None or not args:
            return line
        count = await self.models.followers()
        verb = "follows" if count.effort == 1 else "follow"
        return f"{line}\n{count.effort} of {count.chats} chats {verb} it"

    def _unsent(self, model: str) -> str:
        """Say why ``model`` is sent no effort at all; empty when it is sent one."""
        if self.models.takes_effort(model):
            return ""
        return f"config has {model} effort off"
