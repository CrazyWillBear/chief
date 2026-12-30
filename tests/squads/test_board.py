"""The board's own rules: who a post wakes, as whom, and what is refused."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.peers.envelope import body_of
from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.store import MessageStore
from chief.squads.board import PAGE_POSTS, Board
from chief.squads.mentions import mentioned
from chief.squads.service import SquadService
from chief.squads.shared import shared_dir
from chief.squads.text import POST_CHARS, SquadError
from tests.squads.test_service import manager, squads, told, woken

__all__ = ["manager", "squads", "told", "woken"]  # the service fixtures

LEAD, A, B, SPACED = "web:lead", "web:a", "web:b", "web:a team"
SITE = Squad(1, "site", LEAD, False, "1@x", {A: False, B: False, SPACED: False})


@pytest.mark.parametrize(
    ("text", "woken"),
    [
        ("nothing here", []),
        ("@a look", [A]),
        ("see @web:a.", [A]),
        ("(@b), @a: go", [B, A]),
        ("@a's turn, @a", [A]),
        ("ask @a team about it", [SPACED]),
        ("@a teammate", [A]),
        ("mail me@a or x/@b", []),
        ("run `@a` and\n```\n@dataclass\n```\nthen @b", [B]),
        ("at 5 @ noon", []),
        ("@lead done", [LEAD]),
        ("@owner, it's ready", []),
        ("@owner and @a", [A]),
    ],
)
def test_mentions(text: str, woken: list[str]) -> None:
    assert mentioned(text, SITE) == woken


@pytest.mark.parametrize("text", ["@nobody", "@ab", "@a-b", "@a.py", "@web:zed hi"])
def test_an_unknown_name_is_refused_with_the_valid_ones(text: str) -> None:
    with pytest.raises(SquadError) as refused:
        mentioned(f"hey {text}", SITE)
    for name in ("@lead", "@a", "@b", "@a team", "@owner"):
        assert name in str(refused.value)


def test_the_owner_is_not_offered_their_own_name() -> None:
    with pytest.raises(SquadError) as refused:
        mentioned("@nobody", SITE, from_owner=True)
    assert "@everyone" in str(refused.value) and "@owner" not in str(refused.value)


def test_owner_names_no_session_even_one_called_that() -> None:
    squad = Squad(1, "site", LEAD, False, "1@x", {"web:owner": False})
    assert mentioned("@owner hi", squad) == []
    assert mentioned("@web:owner hi", squad) == ["web:owner"]


@pytest.mark.parametrize("word", ["@all", "@everyone"])
def test_all_and_everyone_name_the_whole_squad(word: str) -> None:
    assert mentioned(f"{word} go", SITE) == [LEAD, A, B, SPACED]


@dataclass
class FakeRouter:
    """Labels as the real one does for owner-only threads, and notes wakes."""

    squads: SquadService
    woken: list[tuple[str, list[str]]] = field(default_factory=list)
    paused: set[str] = field(default_factory=set)

    async def label(self, sender: str, to: str) -> str:
        return "lead" if await self.squads.instructs(sender, to) else "peer"

    async def announce(
        self,
        sender: str,
        post_id: str,
        to: Sequence[str],
        readers: Sequence[str] = (),
    ) -> list[str]:
        self.woken.append((sender, list(to)))
        return [key for key in to if key in self.paused]


@pytest.fixture
def router(squads: SquadService) -> FakeRouter:
    return FakeRouter(squads)


@pytest.fixture
async def board(engine: AsyncEngine, squads: SquadService, router: FakeRouter) -> Board:
    """``site``: web:lead over web:a and web:b."""
    await squads.create("site", "lead")
    await squads.add("site", "a")
    await squads.add("site", "b")
    return Board(BoardStore(make_session_factory(engine)), squads, router)


async def labels(store: MessageStore) -> dict[str, list[str]]:
    return {
        thread: [row.sender_label for row in await store.unread_mail(thread)]
        for thread in (LEAD, A, B)
    }


@pytest.mark.parametrize(
    ("author", "text", "woken"),
    [
        (None, "anyone there?", [LEAD]),
        (None, "@b look", [B]),
        (None, "@lead and @b look", [LEAD, B]),
        (None, "@everyone go", [LEAD, A, B]),
        (None, "@owner here", [LEAD]),
        (LEAD, "for the record", []),
        (LEAD, "@a start", [A]),
        (LEAD, "@all go", [A, B]),
        (A, "done", []),
        (A, "@a to myself", []),
        (A, "@owner it's done", []),
        (A, "@b your turn", [B]),
        (A, "@lead done", [LEAD]),
        (A, "@all done", [LEAD, B]),
        (A, "@everyone done", [LEAD, B]),
    ],
)
async def test_who_a_post_wakes(
    board: Board, router: FakeRouter, author: str | None, text: str, woken: list[str]
) -> None:
    await (board.post(author, text) if author else board.post_as_owner("site", text))
    assert router.woken == [(author or "owner", woken)]


READ = (
    "; the owner and everyone in the squad can read it. You have answered: end your "
    "turn unless you have other work."
)
KEPT_B = (
    "\nkept for b, not woken: paused with you until the owner resumes them, so don't "
    "wait for an answer"
)


@pytest.mark.parametrize(
    ("text", "paused", "said"),
    [
        ("done", [], READ),
        ("@owner done", [], READ),
        ("@lead done", [], "; lead was woken and will answer in its own turn."),
        (
            "@lead and @b",
            [],
            "; lead, b were woken and will each answer in their own turn.",
        ),
        ("@b hi", [B], READ + KEPT_B),
        (
            "@lead and @b",
            [B],
            "; lead was woken and will answer in its own turn." + KEPT_B,
        ),
    ],
)
async def test_a_posts_result_says_what_happens_next(
    board: Board, router: FakeRouter, text: str, paused: list[str], said: str
) -> None:
    router.paused.update(paused)
    posted = await board.post(A, text)
    assert re.sub("^posted p-[0-9a-f]{8}", "", posted) == said


async def test_the_owners_post_says_who_answers(board: Board) -> None:
    posted = await board.post_as_owner("site", "anyone there?")
    assert posted.endswith("; lead was woken and will answer in its own turn.")


async def test_a_members_post_is_always_a_peers(
    board: Board, store: MessageStore
) -> None:
    await board.post(A, "@lead done, @b your turn")
    assert await labels(store) == {LEAD: ["peer"], A: [], B: ["peer"]}


async def test_a_leaders_post_is_lead_only_to_whom_it_mentions(
    board: Board, store: MessageStore
) -> None:
    await board.post(LEAD, "@a start")
    assert await labels(store) == {LEAD: [], A: ["lead"], B: ["peer"]}


async def test_the_owners_post_is_stored_as_the_owners(
    board: Board, store: MessageStore
) -> None:
    await board.post_as_owner("SITE", "@b look")
    assert await labels(store) == {LEAD: ["owner"], A: ["owner"], B: ["owner"]}
    [row] = await store.unread_mail(A)
    assert "from the owner in the squad's group chat]\n@b look\n[end" in row.text


async def test_a_refused_post_stores_nothing(
    board: Board, router: FakeRouter, store: MessageStore
) -> None:
    for text in ("@nobody", " \n", "x" * (POST_CHARS + 1)):
        with pytest.raises(SquadError):
            await board.post(A, text)
    with pytest.raises(SquadError, match="not in a squad"):
        await board.post("web:other", "hi")
    with pytest.raises(SquadError, match="no squad called"):
        await board.post_as_owner("shop", "hi")
    assert router.woken == []
    assert await labels(store) == {LEAD: [], A: [], B: []}


async def test_a_post_that_is_too_long_points_to_the_shared_folder(
    board: Board, squads: SquadService
) -> None:
    [squad] = await squads.all()
    await board.post(A, "x" * POST_CHARS)
    with pytest.raises(SquadError, match="8,000") as refused:
        await board.post(A, "x" * (POST_CHARS + 1))
    assert str(shared_dir(squad.key)) in str(refused.value)


async def test_older_posts_read_back_a_page_at_a_time(board: Board) -> None:
    assert "no posts" in await board.page(B)
    for n in range(PAGE_POSTS + 2):
        await board.post(A, f"post number {n}.")
    newest = await board.page(B)
    assert "number 2." in newest and "number 1." not in newest
    before = newest.split("before=")[1].split()[0].strip("\"'")
    oldest = await board.page(B, before)
    assert "number 0." in oldest and "number 1." in oldest
    assert "number 2." not in oldest and "before=" not in oldest
    with pytest.raises(SquadError, match="p-nope"):
        await board.page(B, "p-nope")
    with pytest.raises(SquadError, match="not in a squad"):
        await board.page("web:other")


async def test_recent_gives_the_newest_posts_oldest_first_and_whether_older_are_left(
    board: Board, engine: AsyncEngine
) -> None:
    [squad] = await SquadStore(make_session_factory(engine)).all()
    for n in range(3):
        await board.post(A, f"post {n}.")

    posts, older = await board.recent(squad.id, 2)
    assert [body_of(post.text) for post in posts] == ["post 1.", "post 2."]
    assert older is True

    posts, older = await board.recent(squad.id, 3)
    assert len(posts) == 3 and older is False


async def test_with_members_talk_off_no_one_can_post(
    board: Board, squads: SquadService, store: MessageStore
) -> None:
    await squads.set_members_talk("site", False)
    for posting in (board.post(A, "hi"), board.post(LEAD, "@a go")):
        with pytest.raises(SquadError, match="members talk is off"):
            await posting
    with pytest.raises(SquadError, match="members talk is off"):
        await board.post_as_owner("site", "@everyone go")
    assert await labels(store) == {LEAD: [], A: [], B: []}
