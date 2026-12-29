"""The board's own rules: who a post wakes, as whom, and what is refused."""

from collections.abc import Sequence
from dataclasses import dataclass, field

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.peers.envelope import body_of
from chief.persistence.board import BoardStore
from chief.persistence.db import make_session_factory
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.store import MessageStore
from chief.squads.board import PAGE_POSTS, Board, mentioned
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
    ],
)
def test_mentions(text: str, woken: list[str]) -> None:
    assert mentioned(text, SITE, may_all=False) == woken


@pytest.mark.parametrize("text", ["@nobody", "@ab", "@a-b", "@a.py", "@web:zed hi"])
def test_an_unknown_name_is_refused_with_the_valid_ones(text: str) -> None:
    with pytest.raises(SquadError) as refused:
        mentioned(f"hey {text}", SITE, may_all=False)
    for name in ("@lead", "@a", "@b", "@a team"):
        assert name in str(refused.value)


def test_all_is_everyone_for_those_who_may() -> None:
    assert mentioned("@all go", SITE, may_all=True) == [LEAD, A, B, SPACED]
    with pytest.raises(SquadError, match="only the leader or the owner"):
        mentioned("@all go", SITE, may_all=False)


@dataclass
class FakeRouter:
    """Labels as the real one does for owner-only threads, and notes wakes."""

    squads: SquadService
    woken: list[tuple[str, list[str]]] = field(default_factory=list)

    async def label(self, sender: str, to: str) -> str:
        return "lead" if await self.squads.instructs(sender, to) else "peer"

    async def announce(
        self, sender: str, post_id: str, to: Sequence[str]
    ) -> str | None:
        self.woken.append((sender, list(to)))
        return None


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


async def test_a_members_post_wakes_the_leader_and_is_always_a_peers(
    board: Board, router: FakeRouter, store: MessageStore
) -> None:
    assert "woke lead, b" in await board.post(A, "done, @b your turn")
    assert router.woken == [(A, [LEAD, B])]
    assert await labels(store) == {LEAD: ["peer"], A: [], B: ["peer"]}


async def test_a_leaders_post_is_lead_only_to_whom_it_mentions(
    board: Board, router: FakeRouter, store: MessageStore
) -> None:
    await board.post(LEAD, "@a start")
    assert router.woken == [(LEAD, [A])]
    assert await labels(store) == {LEAD: [], A: ["lead"], B: ["peer"]}
    assert "woke no one" in await board.post(LEAD, "for the record")


async def test_the_owners_post_is_the_owners_to_everyone(
    board: Board, router: FakeRouter, store: MessageStore
) -> None:
    await board.post_as_owner("SITE", "@b look")
    assert router.woken == [("owner", [LEAD, B])]
    assert await labels(store) == {LEAD: ["owner"], A: ["owner"], B: ["owner"]}
    [row] = await store.unread_mail(A)
    assert "from the owner on the squad board]\n@b look\n[end message p-" in row.text


async def test_a_refused_post_stores_nothing(
    board: Board, router: FakeRouter, store: MessageStore
) -> None:
    for text in ("@all go", "@nobody", " \n", "x" * (POST_CHARS + 1)):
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
