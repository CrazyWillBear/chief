"""A squad's group chat: who a post wakes, as whose words, and reading it back."""

import secrets
import time
from collections.abc import Sequence
from typing import Protocol

from chief.adapters.base import OWNER, SYSTEM
from chief.agent.reply_reminder import GROUP_CHAT, POSTED
from chief.agent.timestamps import stamp
from chief.peers.envelope import PeerMessage, render, session_label
from chief.persistence.board import BoardStore
from chief.persistence.models import SquadPostRow
from chief.squads.mentions import mentioned
from chief.squads.roster import find, squad_for
from chief.squads.shared import shared_dir
from chief.squads.text import POST_CHARS, SquadError, short_name, short_names
from chief.squads.view import SquadView

PAGE_POSTS = 10
_READ = (
    "the owner and everyone in the squad can read it. You have answered: end your "
    "turn unless you have other work."
)


class Messenger(Protocol):
    """The part of the message router (``peers.router``) a board needs."""

    async def label(self, sender: str, to: str) -> str:
        """Say who a session's words are stored as coming from."""
        ...

    async def announce(
        self,
        sender: str,
        post_id: str,
        to: Sequence[str],
        readers: Sequence[str] = (),
    ) -> list[str]:
        """Wake sessions for a stored post; return those it kept from waking.

        ``readers`` are not woken, and read it at their next step if working.
        """
        ...


class Board:
    """Posts to the squads' boards and reads them back."""

    def __init__(
        self, store: BoardStore, squads: SquadView, messenger: Messenger
    ) -> None:
        """Bind the board to its rows and to those it wakes.

        Args:
            store: Holds the posts.
            squads: Says who is in which squad.
            messenger: Labels a session's words and wakes sessions.
        """
        self._store = store
        self._squads = squads
        self._messenger = messenger

    async def post(self, author: str, text: str) -> str:
        """Post a session's words to its own squad's board.

        Args:
            author: The posting session's thread key.
            text: The post.

        Returns:
            What was posted, whom it woke or kept from waking, and what comes next.

        Raises:
            SquadError: If the session is in no squad or the post is refused.
        """
        return await self._post(text, author=author)

    async def post_as_owner(self, squad: str, text: str) -> str:
        """Post the owner's own words; never call it with anyone else's.

        Args:
            squad: The squad's name.
            text: The post.

        Returns:
            What was posted and who will answer.

        Raises:
            SquadError: If there is no such squad or the post is refused.
        """
        return await self._post(text, squad_name=squad)

    async def page(self, thread_key: str, before: str | None = None) -> str:
        """Read a page of the board of a session's squad.

        Args:
            thread_key: The reading session.
            before: Start just before this post; None starts at the newest.

        Returns:
            The posts, oldest first, and how to read the page before them.

        Raises:
            SquadError: If the session is in no squad or ``before`` is no post.
        """
        squad = squad_for(await self._squads.all(), thread_key)
        # One more than a page, to know whether an older one is left.
        posts = await self._store.page(squad.id, PAGE_POSTS + 1, before)
        if posts is None:
            raise SquadError(
                f"there is no post {before} in squad {squad.name}'s group chat"
            )
        shown = posts[-PAGE_POSTS:]
        if not shown:
            return "no posts" if before is None else f"no posts before {before}"
        lines = [f"{stamp(post.created_at)} {post.text}" for post in shown]
        if len(posts) > len(shown):
            lines.append(f"older posts: {GROUP_CHAT} with before={shown[0].key}")
        return "\n\n".join(lines)

    async def recent(
        self, squad_id: int, limit: int
    ) -> tuple[list[SquadPostRow], bool]:
        """Read the newest posts of a squad's board, for the squad page.

        Args:
            squad_id: The squad whose board it is.
            limit: How many posts to return at most; at least 1.

        Returns:
            The posts, oldest first, and whether older posts are left.
        """
        # One more than the limit, to know whether an older post is left.
        posts = await self._store.page(squad_id, limit + 1) or []
        return posts[-limit:], len(posts) > limit

    async def owner_unread(self) -> set[int]:
        """List the squads with posts the owner has not read, by row id."""
        return await self._store.owner_unread()

    async def read_by_owner(self, squad: str, post_id: str) -> None:
        """Mark a squad's group chat read by the owner, up to a post.

        Args:
            squad: The squad's name.
            post_id: The newest post the owner has seen.

        Raises:
            SquadError: If there is no such squad.
        """
        found = find(await self._squads.all(), squad)
        await self._store.set_owner_read(found.id, post_id)

    async def _post(
        self, text: str, *, author: str | None = None, squad_name: str = ""
    ) -> str:
        """Store a post and wake its readers; no ``author`` means the owner."""
        if not text.strip():
            raise SquadError("a post can't be empty")
        # Held until the post is stored, so its squad can't go or change leader.
        async with self._squads.holding() as squads:
            squad = squad_for(squads, author) if author else find(squads, squad_name)
            if squad.members_isolated:
                raise SquadError(
                    f"members talk is off in squad {squad.name}, so it has no "
                    "group chat"
                )
            if len(text) > POST_CHARS:
                raise SquadError(
                    f"a post can have at most {POST_CHARS:,} characters, and this has "
                    f"{len(text):,}; put it in a file in the squad's shared folder, "
                    f"{shared_dir(squad.key)}, and post where it is"
                )
            named = mentioned(text, squad, from_owner=author is None)
            wakes = [key for key in named if key != author]
            if author is None and not wakes:  # so someone always answers the owner
                wakes = [squad.leader]
            label = await self._label(author, squad.leader)
            source = "the owner" if author is None else session_label(author)
            # Minted after the text was written, so no text can fake its end.
            post_id = f"p-{secrets.token_hex(4)}"
            message = PeerMessage(post_id, author or OWNER, squad.name, text)
            row = SquadPostRow(
                key=post_id,
                squad_id=squad.id,
                author=author,
                label=label,
                text=render(
                    message,
                    f"{source} in the squad's group chat",
                    untrusted=label == SYSTEM,
                ),
                created_at=time.time(),
            )
            await self._store.insert(
                row, {key: await self._label(author, key) for key in wakes}
            )
        others = {squad.leader, *squad.members}.difference(wakes, [author])
        kept = await self._messenger.announce(
            author or OWNER, post_id, wakes, sorted(others)
        )
        result = f"{POSTED}{post_id}; {_next([k for k in wakes if k not in kept])}"
        if kept:
            result += (
                f"\nkept for {short_names(kept)}, not woken: paused with you until the "
                "owner resumes them, so don't wait for an answer"
            )
        return result

    async def _label(self, author: str | None, reader: str) -> str:
        if author is None:
            return OWNER
        return await self._messenger.label(author, reader)


def _next(woken: list[str]) -> str:
    """Say what follows a post, so its author does not post again to make sure."""
    match woken:
        case []:
            return _READ
        case [one]:
            return f"{short_name(one)} was woken and will answer in its own turn."
        case _:
            names = short_names(woken)
            return f"{names} were woken and will each answer in their own turn."
