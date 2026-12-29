"""A squad's message board: who a post wakes, as whose words, and reading it back."""

import re
import secrets
import time
from collections.abc import Sequence
from typing import Protocol

from chief.adapters.base import OWNER, SYSTEM
from chief.agent.timestamps import stamp
from chief.peers.envelope import PeerMessage, render, session_label
from chief.persistence.board import BoardStore
from chief.persistence.models import SquadPostRow
from chief.persistence.squads import Squad
from chief.squads.roster import find, squad_for
from chief.squads.shared import shared_dir
from chief.squads.text import POST_CHARS, SquadError, short_name, short_names
from chief.squads.view import SquadView

PAGE_POSTS = 10
_ALL = "all"
# Code holds an @ that names no one: a decorator, a package scope.
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)


class Messenger(Protocol):
    """The part of the message router (``peers.router``) a board needs."""

    async def label(self, sender: str, to: str) -> str:
        """Say who a session's words are stored as coming from."""
        ...

    async def announce(
        self, sender: str, post_id: str, to: Sequence[str]
    ) -> str | None:
        """Wake sessions for a stored post; return any loop warning."""
        ...


def mentioned(text: str, squad: Squad, may_all: bool) -> list[str]:
    """Find the sessions a post names with ``@``, outside code.

    Args:
        text: The post.
        squad: The squad whose sessions may be named.
        may_all: Whether the author may use ``@all``.

    Returns:
        Their thread keys, each once, in the order named.

    Raises:
        SquadError: For a name that is not in the squad, or a refused ``@all``.
    """
    everyone = [squad.leader, *squad.members]
    names = {name: [key] for key in everyone for name in (key, short_name(key))}
    names[_ALL] = everyone
    known = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    mention = re.compile(rf"(?<![\w./+-])@(?:({known})(?![\w-]|[.:/]\w)|(\w[\w.:/-]*))")
    found: dict[str, None] = {}
    for name, unknown in mention.findall(_CODE.sub(" ", text)):
        if unknown:
            valid = ", ".join(f"@{short_name(key)}" for key in everyone)
            raise SquadError(
                f"@{unknown.rstrip('.:/-')} is not in squad {squad.name}; the names "
                f"are {valid}. Put an @ that names no one in `backticks`"
            )
        if name == _ALL and not may_all:
            raise SquadError("only the leader or the owner can use @all")
        found.update(dict.fromkeys(names[name]))
    return list(found)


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
            What was posted and whom it woke, with any loop warning.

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
            What was posted and whom it woke.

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
            raise SquadError(f"there is no post {before} on squad {squad.name}'s board")
        shown = posts[-PAGE_POSTS:]
        if not shown:
            return "no posts" if before is None else f"no posts before {before}"
        lines = [f"{stamp(post.created_at)} {post.text}" for post in shown]
        if len(posts) > len(shown):
            lines.append(f"older posts: squad_post with before={shown[0].key}")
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

    async def _post(
        self, text: str, *, author: str | None = None, squad_name: str = ""
    ) -> str:
        """Store a post and wake its readers; no ``author`` means the owner."""
        if not text.strip():
            raise SquadError("a post can't be empty")
        # Held until the post is stored, so its squad can't go or change leader.
        async with self._squads.holding() as squads:
            squad = squad_for(squads, author) if author else find(squads, squad_name)
            if len(text) > POST_CHARS:
                raise SquadError(
                    f"a post can have at most {POST_CHARS:,} characters, and this has "
                    f"{len(text):,}; put it in a file in the squad's shared folder, "
                    f"{shared_dir(squad.key)}, and post where it is"
                )
            named = mentioned(text, squad, may_all=author in (None, squad.leader))
            wakes = [k for k in dict.fromkeys([squad.leader, *named]) if k != author]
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
                    f"{source} on the squad board",
                    untrusted=label == SYSTEM,
                ),
                created_at=time.time(),
            )
            await self._store.insert(
                row, {key: await self._label(author, key) for key in wakes}
            )
        warning = await self._messenger.announce(author or OWNER, post_id, wakes)
        woke = short_names(wakes) if wakes else "no one"
        done = f"posted {post_id} on squad {squad.name}'s board; woke {woke}"
        # The owner is not a session that could be looping.
        return f"{done}\n{warning}" if warning and author else done

    async def _label(self, author: str | None, reader: str) -> str:
        if author is None:
            return OWNER
        return await self._messenger.label(author, reader)
