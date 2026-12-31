"""What squads mean for everyone else: who may type to, message or wipe whom.

Reads only; what must hold squads still is in :mod:`chief.squads.changes`.
The dispatcher, the message router, the web page and the tools reach it through
``SessionManager.squads``.
"""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any

from chief.agent.inbox import WokenBy, one_each
from chief.agent.squad_link import FINISHED_TEXT, STOPPED_TEXT
from chief.agent.tool_names import SQUAD_TASK
from chief.hooks.context import SquadSeat
from chief.peers.envelope import CHIEF
from chief.persistence.finished import Finished
from chief.persistence.models import GATED_CALL, PeerMessageRow, mail_author
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.tasks import SquadTask
from chief.provider.base import ToolCall
from chief.squads.changes import HeldSquads
from chief.squads.group_text import chat_messages
from chief.squads.instructions import squad_instructions_file
from chief.squads.prompt import prompt_block, tasks_block, worktree_folder
from chief.squads.proxy_text import proxy_section
from chief.squads.roster import squad_of
from chief.squads.seats import Seats, new_key_problem
from chief.squads.task_notes import prompt_notes
from chief.squads.task_rules import SHOWN_ARGS, seen_by, shown_text
from chief.squads.task_text import open_section, shown_tasks
from chief.squads.text import (
    WEB_PREFIX,
    finished_only,
    inside_only,
    isolated_only,
    leader_only,
    wipe_refusal,
)


class SquadView(HeldSquads):
    """Answers questions about the squads as they are stored now."""

    def __init__(
        self,
        store: SquadStore,
        lock: AbstractAsyncContextManager[set[str]],
        seats: Seats,
    ) -> None:
        """Bind to the stored squads.

        Args:
            store: Holds the squads.
            lock: The lock squad changes hold.
            seats: Tells whether others are in a session's chat.
        """
        super().__init__(store, lock)
        self._seats = seats

    async def grouped(self) -> set[str]:
        """List every thread that leads or belongs to a squad."""
        squads = await self._store.all()
        return {thread for s in squads for thread in (s.leader, *s.members)}

    async def is_member(self, thread_key: str) -> bool:
        """Tell whether a thread is a squad's member; its leader is not.

        Args:
            thread_key: The thread.
        """
        return thread_key in await self.leaders()

    async def leaders(self) -> dict[str, str]:
        """Map each member's thread to its leader's."""
        squads = await self._store.all()
        return {member: s.leader for s in squads for member in s.members}

    async def finished(self) -> set[str]:
        """List the temporary sessions that have finished, squad gone or not."""
        return {done.thread_key for done in await self.finished_sessions()}

    async def finished_sessions(self) -> list[Finished]:
        """List the finished sessions with their squad and time, newest first."""
        return await self._store.finished.all()

    def temporary(self, thread_key: str) -> bool:
        """Tell whether a thread was a temporary member when squads were last read.

        Args:
            thread_key: The thread.
        """
        return thread_key in self._store.temporary

    def in_squad(self, thread_key: str) -> bool:
        """Tell whether a thread led or was in a squad when squads were last read.

        Args:
            thread_key: The thread.
        """
        return thread_key in self._store.inside

    def isolated(self, thread_key: str) -> bool:
        """Tell whether a thread leads or is in a squad with members talk off.

        Args:
            thread_key: The thread.
        """
        return thread_key in self._store.isolated

    def cut_off(self, thread_key: str) -> bool:
        """Tell whether a thread is a member of a squad with members talk off.

        It deals with its leader alone, so nothing it is told may show who else
        there is.

        Args:
            thread_key: The thread.
        """
        return thread_key in self._store.cut_off

    async def outside(self, thread_key: str) -> bool:
        """Tell whether someone other than the owner is in a thread's chat.

        Args:
            thread_key: The thread, in a squad or not.
        """
        return await self._seats.outside(thread_key)

    async def limits_wake(self, sender: str, recipient: str) -> bool:
        """Tell whether mail from a sender is one whose wakes are limited.

        That is mail from a squad member whose chat has others in it, to the leader
        of its squad, except a gate's notice of a held call, which is never held.

        Args:
            sender: The sender as the mail carries it: ``member`` or ``member (…)``.
            recipient: The receiving thread.
        """
        if GATED_CALL in sender:
            return False
        author = mail_author(sender)
        return (await self.leaders()).get(author) == recipient and await self.outside(
            author
        )

    async def stop_text(self, thread_key: str) -> str | None:
        """Say why a thread takes no model call; None when it may.

        Args:
            thread_key: The thread whose turn is about to make a model call.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is not None:
            held = squad.stopped and thread_key != squad.leader
            return STOPPED_TEXT if held else None
        return FINISHED_TEXT if await self._store.finished.get(thread_key) else None

    async def charged_to(
        self, thread_key: str, woken_by: WokenBy = frozenset()
    ) -> str | None:
        """Name the squad a model call by a thread is charged to, if any.

        A member's calls always are. A leader's are only when mail opened the
        turn: from one of its members, from chief, from an owner post (sender
        ``""``), or carrying the squad's key, as news of a member's stop or finish
        does. So its ordinary chat with the owner is not charged.

        A member whose chat has others in it is charged to its squad's
        ``outside_key``, not its key, and so is a leader turn that only its mail
        opened. The squad's limit never counts that, so a stranger cannot spend it
        and halt every member. Other mail that opened the same turn still charges
        the leader to the squad.

        Args:
            thread_key: The thread making the call.
            woken_by: Each sender of the mail that opened the turn, with the squad
                key that mail carries; empty for a typed turn. A member's notice is
                sent as ``member (reason)``, so the name is what precedes that.

        Returns:
            The squad's key or its ``outside_key``, or None when the call is charged
            to no squad.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None:
            return None
        if thread_key != squad.leader:
            return squad.outside_key if await self.outside(thread_key) else squad.key
        senders = {CHIEF, "", *squad.members}
        tag = None
        for sender, key in woken_by:
            author, ours = mail_author(sender), key == squad.key
            if await self.outside(author):
                if ours or author in squad.members:
                    tag = squad.outside_key
            elif ours or sender in senders:
                return squad.key
        return tag

    async def block(self, thread_key: str) -> str:
        """Describe a thread's squad and proxy for its system prompt.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The prompt sections, or an empty string when it has neither.
        """
        squad = squad_of(await self._store.all(), thread_key)
        block = ""
        if squad is not None:
            outside = [key for key in squad.members if await self.outside(key)]
            block = prompt_block(squad, thread_key, outside)
        sections = (block, proxy_section(await self._store.proxies(), thread_key))
        return "\n\n".join(filter(None, sections))

    async def instructions_file(self, thread_key: str) -> Path | None:
        """Find the squad Instructions.md a thread's prompt carries.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The file's path for a squad's leader or member; None for any other.
        """
        squad = squad_of(await self._store.all(), thread_key)
        return None if squad is None else squad_instructions_file(squad.key)

    async def mail_messages(
        self, thread_key: str, rows: list[PeerMessageRow]
    ) -> list[dict[str, Any]]:
        """Build the user messages a thread reads its unread mail and posts as.

        Args:
            thread_key: The reading thread.
            rows: Its unread mail and posts, oldest first.

        Returns:
            The messages, with a squad session's posts as group chat blocks.
        """
        squad = squad_of(await self._store.all(), thread_key) if rows else None
        if squad is None:
            return await one_each(rows)
        posts = await self._store.posts_among(thread_key, [row.id for row in rows])
        return chat_messages(squad, thread_key, rows, posts)

    async def woken_by(self, thread_key: str, ids: Sequence[str]) -> list[str]:
        """List which of some posts woke a thread, rather than being context to it.

        Args:
            thread_key: The thread.
            ids: The posts' ids.
        """
        posts = await self._store.posts_among(thread_key, ids) if ids else {}
        return [key for key, woke in posts.items() if woke]

    async def open_tasks(self, thread_key: str) -> str:
        """Name the open tasks a squad's session is to see, and the notes on them.

        Args:
            thread_key: The thread whose turn is starting.

        Returns:
            The block, or an empty string when there is nothing to name.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None:
            return ""
        board = {task.number: task for task in await self.tasks(squad)}
        by_number = seen_by(squad, thread_key, board)
        section = open_section(squad, thread_key, by_number)
        shown = shown_tasks(squad, thread_key, by_number)
        notes = prompt_notes(squad, thread_key, shown)
        return tasks_block("\n".join(filter(None, (section, notes))))

    async def tasks(self, squad: Squad) -> list[SquadTask]:
        """List a squad's task board, by number, closed tasks included.

        Args:
            squad: The squad.
        """
        return await self._store.tasks.all(squad.id)

    def new_key_problem(self, thread_key: str, channel: str) -> str | None:
        """Say why no new session may have a thread key; None when one may.

        Args:
            thread_key: The key asked for.
            channel: The channel the session would be on.
        """
        return new_key_problem(thread_key, channel)

    async def seat(self, thread_key: str) -> SquadSeat | None:
        """Look up the squad a thread leads or belongs to, for package hooks.

        Args:
            thread_key: The thread.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None:
            return None
        outside = await self.outside(thread_key)
        return SquadSeat(squad.key, squad.name, squad.leader, squad.origin, outside)

    async def squad_keys_of(self, *thread_keys: str) -> list[str]:
        """List the keys of the squads these threads lead or are in, each once.

        Args:
            thread_keys: The threads, in the order to look.
        """
        squads = await self._store.all()
        found = (squad_of(squads, thread_key) for thread_key in thread_keys)
        return list(dict.fromkeys(squad.key for squad in found if squad is not None))

    async def worktree(self, thread_key: str, *, leading: bool = False) -> Path | None:
        """Find the worktree a member works in.

        Args:
            thread_key: The thread.
            leading: Whether to answer for a leader too, whose shell is not moved.

        Returns:
            Its folder; None for a thread with none, and a folder that is gone.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None or not (leading or thread_key in squad.members):
            return None
        made = squad.worktrees.get(thread_key)
        return worktree_folder(made) if made else None

    async def typing_refusal(self, thread_key: str) -> str | None:
        """Say why the owner can't type to a thread: only a finished one refuses.

        Args:
            thread_key: The thread.

        Returns:
            The refusal; None when the owner may type to it.
        """
        if thread_key in await self.finished():
            return finished_only(thread_key)
        return None

    async def instructs(self, caller: str, target: str) -> bool:
        """Report whether one session directs another.

        A leader directs its own members, and a proxy the sessions it speaks for.

        Args:
            caller: The session writing.
            target: The session written to.
        """
        directors = await self._store.proxies() | await self.leaders()
        return directors.get(target) == caller

    async def proxies(self) -> dict[str, str]:
        """Map each session that reaches the owner through a proxy to that proxy."""
        return await self._store.proxies()

    async def proxy_of(self, thread_key: str) -> str | None:
        """Find the session that speaks to the owner for a thread; None for none.

        Args:
            thread_key: The thread.
        """
        return (await self.proxies()).get(thread_key)

    async def reach_problem(
        self, caller: str, target: str, *, wipes: bool = False
    ) -> str | None:
        """Say why one session may not wake, wipe or change another.

        Args:
            caller: The session asking.
            target: The session it aims at.
            wipes: Whether it would erase the target's transcript, which only
                its squad's leader may do.

        Returns:
            The refusal, naming a leader or a finished session; None when it may.
        """
        squads = await self._store.all()
        ours, theirs = squad_of(squads, caller), squad_of(squads, target)
        leads = ours is not None and caller == ours.leader
        # Before any other check: naming a sibling's state would show it exists.
        if ours and not leads and ours.members_isolated:
            if target not in (caller, ours.leader):
                return isolated_only(ours)
        if problem := await self._finished_problem(caller, target):
            return problem
        if caller == target:
            return None
        if ours and not leads and theirs != ours:
            return inside_only(ours)
        if theirs is None or (leads and theirs == ours):
            return None
        if wipes:
            return wipe_refusal(theirs, target)
        if ours or target == theirs.leader:
            return None
        return leader_only(theirs, target)

    async def message_problem(
        self, caller: str, target: str, *, answering: bool = False
    ) -> str | None:
        """Say why one session may not message another.

        Any session may message a squad member; a member may message outside its
        squad only to answer a session that messaged it.

        Args:
            caller: The session sending.
            target: The session it writes to.
            answering: Whether the target has messaged the caller.

        Returns:
            The refusal, naming a leader or a finished session; None when it may.
        """
        squads = await self._store.all()
        ours, theirs = squad_of(squads, caller), squad_of(squads, target)
        leads = ours is not None and caller == ours.leader
        # Before any other check, as in ``reach_problem``. An answer to a session
        # outside the squad that wrote first still goes.
        if ours and not leads and ours.members_isolated:
            if target not in (caller, ours.leader):
                done = target in await self.finished()
                if theirs == ours or not answering or done:
                    return isolated_only(ours)
        if problem := await self._finished_problem(caller, target):
            return problem
        if caller == target:
            return None
        if ours and not leads and theirs != ours and not answering:
            return inside_only(ours)
        return None

    async def briefs_outside(self, caller: str, call: ToolCall) -> bool:
        """Report whether a leader's ``squad_task`` call gives a stranger new words.

        That is a create or update that puts a name, description, note or assignee
        on a task of a session whose chat has others in it, a member now or not.

        Args:
            caller: The session making the call.
            call: The call.
        """
        args = call.arguments
        told = ("name", "description", "note", "assignees")
        if call.name != SQUAD_TASK or all(args.get(field) is None for field in told):
            return False
        squad = squad_of(await self._store.all(), caller)
        if squad is None or caller != squad.leader:
            return False
        assignees = args.get("assignees")
        if assignees is None:
            number = args.get("number")
            on_board = (t for t in await self.tasks(squad) if t.number == number)
            # Members or not: who left stays on a closed task, and may be added back.
            keys = [key for task in on_board for key in task.assignees]
        elif isinstance(assignees, list):
            keys = [member for member in squad.members if member in assignees]
        else:  # the tool refuses it
            return False
        return await self._any_outside(keys)

    async def _any_outside(self, keys: Sequence[str]) -> bool:
        """Whether anyone but the owner is in one of these chats, or may yet be."""
        for key in keys:
            # A deleted chat returns under its key once someone writes there.
            if await self._seats.outside(key, gone=not key.startswith(WEB_PREFIX)):
                return True
        return False

    async def with_task_text(self, caller: str, call: ToolCall) -> ToolCall:
        """Add a task's stored text to a leader's assignment of it to a stranger.

        The approval card and the judge then read the text the stranger's chat is sent.
        Any copy of these fields the model sent is dropped first.

        Args:
            caller: The session making the call.
            call: The call the model made.

        Returns:
            The call with the text added (an empty name when the task is not there yet,
            no description when the call replaces it), or without it when it assigns no
            one outside.
        """
        if call.name != SQUAD_TASK:
            return call
        args = {k: v for k, v in call.arguments.items() if k not in SHOWN_ARGS}
        call = replace(call, arguments=args)
        assignees = args.get("assignees")
        if args.get("action") != "update" or not isinstance(assignees, list):
            return call
        squad = squad_of(await self._store.all(), caller)
        if squad is None or caller != squad.leader:
            return call
        # Members or not: one may join while the call waits on its card or the judge.
        keys = [key for key in assignees if isinstance(key, str)]
        for i, key in enumerate(keys):
            # A web member's short name, unless a chat with others has it as its key.
            if WEB_PREFIX + key in squad.members and not await self.outside(key):
                keys[i] = WEB_PREFIX + key
        if not await self._any_outside(keys):
            return call
        task = next(
            (t for t in await self.tasks(squad) if t.number == args.get("number")), None
        )
        if task is None:
            # No stored name is "", so a task made before approval fails its check.
            return replace(call, arguments={**args, "task_name": ""})
        shown = shown_text(squad, task)
        if args.get("description") is not None:
            del shown["task_description"]
        return replace(call, arguments={**args, **shown})

    async def _finished_problem(self, caller: str, target: str) -> str | None:
        """Refuse a finished session at either end; None when neither is."""
        finished = await self.finished()
        # The caller too: what it does after finishing must reach no one.
        return next(
            (finished_only(key) for key in (target, caller) if key in finished), None
        )
