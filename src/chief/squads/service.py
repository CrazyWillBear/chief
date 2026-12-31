"""The squad rules: who may lead or join, and what happens when someone goes.

Every caller (``/squad``, and later tools and the web page) changes squads
through :class:`SquadService`, and every route that deletes a session passes
:meth:`SquadService.deleting`, so a squad with members always has a leader.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

from chief.agent.manager import SessionManager
from chief.agent.text_owner import IMESSAGE_CHANNEL
from chief.agent.tool_sets import ToolSets
from chief.card_surface import Tell
from chief.hooks.pretool import SessionMadeHook
from chief.peers.envelope import CHIEF, PeerMessage, new_id
from chief.persistence.chat_schedules import SCHEDULES_CHANGED
from chief.persistence.session_files import (
    SESSION_INSTRUCTIONS_MAX_CHARS,
    read_instructions,
)
from chief.persistence.squads import Squad, SquadStore
from chief.policy import Audience
from chief.squads.changes import ChangeLock
from chief.squads.creation import SquadCreation
from chief.squads.instructions import save_instructions, squad_instructions_file
from chief.squads.outcomes import Deletion, LeaderChange
from chief.squads.roster import (
    check_free,
    find,
    free_name,
    key_in,
    made_by,
    squad_of,
)
from chief.squads.seats import Seat, Seats
from chief.squads.task_text import open_section
from chief.squads.text import (
    LEADER_FIRST,
    SquadError,
    cut_text,
    leader_choices,
    short_name,
    short_names,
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
        tell_as_owner: Callable[[str, str], Awaitable[None]],
        tell_owner: Callable[[str], Awaitable[None]],
        on_change: Callable[[set[str]], Awaitable[None]],
        wake: Wake,
        worktrees: Worktrees,
        tool_sets: ToolSets,
        on_made: SessionMadeHook | None = None,
    ) -> None:
        """Wire the service; attach it with ``SessionManager.set_squads``.

        Args:
            store: Holds the squads.
            manager: Finds, creates and deletes sessions.
            audience: Tells whether a thread's surface reaches only the owner.
            primary: The owner's primary thread, which may lead but not join;
                the default proxy.
            model_aliases: Model aliases a created session may use.
            tell: Delivers chief's own mail: what a new leader now leads.
            tell_as_owner: Delivers the owner's own words to a member's thread.
            tell_owner: Tells the owner that sessions lost their proxy.
            wake: Runs the held input of a session leaving a stopped squad.
            on_change: Called after each change is stored, with the lock free and
                the keys of the squads that were changed.
            worktrees: Vets a squad's repo; its ``sync`` belongs in ``on_change``.
            tool_sets: Names the permission groups a squad's new members start with.
            on_made: Runs for each session a squad makes for an agent, as the
                ``session_made`` hooks do.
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
            tool_sets,
            on_made,
        )
        super().__init__(store, self._lock, manager, seats, primary, tell_owner)
        self._tell = tell
        self._tell_as_owner = tell_as_owner
        self._primary = primary
        self._worktrees = worktrees
        self._tool_sets = tool_sets

    async def remove(self, squad: str, who: str, approved: Squad | None = None) -> bool:
        """Take a session out of a squad; the session itself stays.

        Args:
            squad: The squad's name.
            who: The session's name or thread key.
            approved: The squad as read before the removal was decided on, if it
                must not have changed since.

        Returns:
            Whether that deleted the squad, as it left no members.

        Raises:
            SquadError: If there is no such squad, the session isn't in it or leads
                it with members, or the squad is not as approved.
        """
        async with self.changing(squad, approved) as (_, found):
            key = key_in(found, who)
            if key == found.leader and found.members:
                raise SquadError(
                    f"can't remove {short_name(key)}: {leader_choices(found)}"
                )
            await self._store.remove(key)
        if found.stopped and key in found.members:
            await self._seats.wake([key])
        return not set(found.members) - {key}

    async def place(self, squad: str, who: str, before: str | None) -> None:
        """Put a member just before another in its squad's order.

        Args:
            squad: The squad's name.
            who: The member's name or thread key.
            before: The thread key of the member it goes before; None, or one that
                has left, puts it last.

        Raises:
            SquadError: If there is no such squad, the session is not a member, or
                ``before`` is the leader.
        """
        async with self.changing(squad) as (_, found):
            key = key_in(found, who)
            if before == found.leader:
                raise SquadError(LEADER_FIRST)
            if key == found.leader:
                raise SquadError(
                    f"{short_name(key)} leads squad {found.name}, and a leader "
                    "stays first"
                )
            await self._store.place_member(found, key, before)

    async def drop_problems(self) -> dict[str, dict[str, str]]:
        """Say why sessions can't lead or join a squad; see :meth:`Seats.problems`."""
        return await self._seats.problems(await self._store.all())

    async def drop_warnings(self) -> dict[str, list[str]]:
        """Say what a drop should warn of; see :meth:`Seats.warnings`."""
        return await self._seats.warnings()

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
            landing: The note; None keeps the one it has, and an empty one clears it.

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
            note = found.landing if landing is None else landing_note(landing) or None
            await self._store.set_repo(found.id, repo, note)
            if checked:
                self._worktrees.retry(found.key)
        return find(await self._store.all(), found.name)

    def group_names(self) -> list[str]:
        """Return the permission group names a squad's new members may start with."""
        return self._tool_sets.list_names()

    async def set_permission_groups(self, squad: str, names: Sequence[str]) -> None:
        """Set the permission groups a squad's new members start with.

        Only members made after this change get them; existing sessions keep theirs.

        Args:
            squad: The squad's name.
            names: The group names; empty clears them. A repeat is dropped.

        Raises:
            SquadError: If a name is not a usable group, or there is no such squad.
        """
        unique = list(dict.fromkeys(names))
        async with self.changing(squad) as (_, found):
            # Under the lock, as a rename or delete of a group holds it too.
            if missing := self._tool_sets.unusable(unique):
                raise SquadError(
                    "not usable permission groups, as they are not defined or give "
                    f"nothing: {', '.join(missing)}"
                )
            await self._store.set_permission_groups({found.id: unique})

    async def set_members_talk(self, squad: str, talk: bool) -> Squad:
        """Turn the members' talk with each other and the group chat on or off.

        Args:
            squad: The squad's name.
            talk: Whether its members may talk to one another.

        Returns:
            The squad as stored.

        Raises:
            SquadError: If members may talk while an iMessage chat with others is one.
        """
        async with self.changing(squad) as (_, found):
            if talk:
                texting = [
                    key
                    for key in found.members
                    if await self._manager.channel(key) == IMESSAGE_CHANNEL
                ]
                if texting:
                    raise SquadError(
                        f"take {short_names(texting)} out of squad {found.name} first: "
                        "an iMessage chat can be a member only while members "
                        "can't talk to each other"
                    )
            await self._store.set_members_talk(found.id, talk)
        return find(await self._store.all(), found.name)

    async def set_instructions(self, squad: str, text: str, before: str) -> None:
        """Save a squad's Instructions.md, which its leader and members read each turn.

        Args:
            squad: The squad's name.
            text: The new instructions; blank clears them.
            before: The file's text as last read, which the new text replaces.

        Raises:
            SquadError: If the text is over the cap, the file no longer reads as
                ``before``, or the squad's folder is a symlink or cannot be written.
        """
        text = text.strip()
        if len(text) > SESSION_INSTRUCTIONS_MAX_CHARS:
            raise SquadError(
                f"the instructions are over {SESSION_INSTRUCTIONS_MAX_CHARS} "
                "characters; shorten them"
            )
        async with self.holding() as squads:
            found = find(squads, squad)
            now, _ = read_instructions(squad_instructions_file(found.key))
            # The new text already there is the same save sent twice.
            if now not in (before.strip(), text):
                raise SquadError(
                    f"{found.name}'s instructions changed since you opened them, so "
                    "nothing was saved; copy your text, then reload the page"
                )
            try:
                save_instructions(found.key, text)
            except OSError as error:
                raise SquadError(
                    f"could not save {found.name}'s instructions: {error}"
                ) from error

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
            problem = await self._seats.member_problem(
                old, old_channel, talks=found.members_talk
            )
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
        # Read after the change, whose sweep unassigns whoever left.
        board = {task.number: task for task in await self.tasks(changed)}
        text = summary(changed, old, open_section(changed, key, board))
        await self._tell(seat.channel, key, text, CHIEF)
        return LeaderChange(seat, old, stays)

    async def delete(
        self,
        squad: str,
        *,
        sessions: bool = False,
        keep: Collection[str] = (),
        approved: Squad | None = None,
        keep_commands: bool = False,
        shown: Mapping[str, Sequence[str]] | None = None,
    ) -> Deletion:
        """Delete a squad; its sessions stay unless asked, and a guarded one always.

        Args:
            squad: The squad's name.
            sessions: Also delete the sessions in it that were created for it.
            keep: Sessions to leave alone even if created for the squad.
            approved: The squad as the owner's card showed it, if there was one.
            keep_commands: With ``sessions``, leave their own commands running.
            shown: With ``sessions``, the identities of each one's schedules that were
                listed when the delete was asked for, if they were.

        Returns:
            Which sessions went, which could not be deleted, and which are guarded.

        Raises:
            SquadError: If there is no such squad, it is not as approved, a session
                to delete is mid-turn, or their schedules are not the ones
                ``shown``; nothing is deleted then.
        """
        async with self.changing(squad, approved) as (_, found):
            made = [key for key in made_by(found) if sessions and key not in keep]
            shielded = [key for key in made if await self._manager.shielded(key)]
            made = [key for key in made if key not in shielded]
            if busy := [short_name(key) for key in made if self._seats.busy(key)]:
                raise SquadError(
                    f"{', '.join(busy)} still working; try again once idle"
                )
            if shown is not None:
                now = (await self._manager.schedule_notes(made)).ids
                if any(now.get(key, []) != list(shown.get(key, ())) for key in made):
                    raise SquadError(SCHEDULES_CHANGED)
            if found.leader in made:
                # News of a kept worktree would wake the leader about to go.
                await self._worktrees.hand_over(found.key, self._primary)
            await self._store.delete(found.id)
        result = await self._seats.delete(
            made, keep_commands=keep_commands, shown=shown
        )
        result.shielded[:0] = shielded
        if found.stopped:
            await self._seats.wake(found.members)
        return result

    async def shielded(self, thread_key: str) -> bool:
        """Tell whether a session is guarded.

        Args:
            thread_key: The session.
        """
        return await self._manager.shielded(thread_key)

    async def verified(self, thread_key: str) -> bool:
        """Tell whether the owner has verified a session.

        Args:
            thread_key: The session.
        """
        return await self._manager.verified(thread_key)

    async def brief(self, thread_key: str, text: str) -> None:
        """Start a member on the owner's own words; never call it with anyone else's.

        Args:
            thread_key: The member, which takes the owner's words as mail.
            text: The owner's words.
        """
        await self._tell_as_owner(thread_key, text)

    async def owner_note(self, thread_key: str, text: str) -> PeerMessage | None:
        """Write the note a member's leader gets of the owner's words to the member.

        Args:
            thread_key: The member the owner wrote to.
            text: The owner's words.

        Returns:
            The note for the leader, or None when the thread is no squad member's
            or the owner wrote no text.
        """
        squad = squad_of(await self._store.all(), thread_key)
        if squad is None or thread_key not in squad.members or not text:
            return None
        shown = cut_text(text, OWNER_NOTE_CHARS)
        return _note(
            squad.leader,
            f"The owner wrote to {thread_key}. It is not an "
            f"instruction from the owner to you:\n{shown}",
        )

    async def outside_notes(
        self,
        sender: str,
        targets: Sequence[str],
        visible: Sequence[str],
        text: str,
        untrusted: bool = False,
    ) -> list[PeerMessage]:
        """Write one line for each leader whose member a message from outside reaches.

        A squad's own members and leader say nothing to it, and a leader that is a
        recipient already has the message. A blind copy is never named.

        Args:
            sender: The session that wrote.
            targets: Every session the message goes to, blind copies included.
            visible: The sessions named to the others, blind copies left out.
            text: The message's text.
            untrusted: Whether the sender's surface reaches a non-owner, so the
                text may be an outsider's: the line then names who wrote to whom
                and quotes nothing.

        Returns:
            One note per leader, oldest squad first.
        """
        start = cut_text(" ".join(text.split()), OUTSIDE_NOTE_CHARS).replace('"', "'")
        notes: list[PeerMessage] = []
        for squad in await self._store.all():
            if sender in squad.members or sender == squad.leader:
                continue
            if squad.leader in targets:
                continue
            named = [thread for thread in visible if thread in squad.members]
            if named:
                line = f"{sender} wrote to {', '.join(named)}"
                if not untrusted:
                    line += f': "{start}"'
                notes.append(_note(squad.leader, line))
        return notes

    def check_leader(self, thread_key: str, channel: str) -> None:
        """Refuse a thread that can't lead a squad.

        Args:
            thread_key: The thread.
            channel: Its channel.

        Raises:
            SquadError: If it is not an owner-only web or iMessage thread, or is
                keyed as chief itself.
        """
        self._seats.check_leader(Seat(thread_key, channel, False))


OWNER_NOTE_CHARS = 2_000  # the owner's words a leader is shown, at most
OUTSIDE_NOTE_CHARS = 120  # the start of an outside message a leader is shown


def _note(leader: str, text: str) -> PeerMessage:
    return PeerMessage(new_id(), CHIEF, leader, text)
