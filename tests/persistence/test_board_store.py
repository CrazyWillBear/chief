"""Board rows: who is owed which post, and what goes when a seat or squad does."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.persistence.board import RECENT_POSTS, BoardStore
from chief.persistence.db import SessionFactory, make_session_factory
from chief.persistence.models import PeerMessageRow, SquadPostRow
from chief.persistence.squads import Squad, SquadStore
from chief.persistence.store import MessageStore
from chief.provider.images import MAIL_ID_KEY

LEAD, A, B = "web:lead", "web:a", "web:b"


class Box:
    """A squad store, a board and a message store over one database."""

    def __init__(self, factory: SessionFactory) -> None:
        self.factory = factory
        self.squads = SquadStore(factory)
        self.board = BoardStore(factory)
        self.mail = MessageStore(factory)
        self._at = 0.0

    async def post(
        self,
        squad: Squad,
        key: str,
        author: str | None = A,
        label: str = "peer",
        **wakes: str,
    ) -> None:
        self._at += 1
        row = SquadPostRow(
            key=key,
            squad_id=squad.id,
            author=author,
            label=label,
            text=f"body {key}",
            created_at=self._at,
        )
        await self.board.insert(row, {f"web:{who}": how for who, how in wakes.items()})

    async def unread(self, thread: str) -> list[tuple[str, str]]:
        rows = await self.mail.unread_mail(thread)
        return [(row.id, row.sender_label) for row in rows]

    async def read(self, thread: str, *keys: str) -> None:
        entries = [{"role": "user", "content": k, MAIL_ID_KEY: k} for k in keys]
        await self.mail.append(thread, entries)

    async def count(self, table: str) -> int:
        async with self.factory() as db:
            return int(await db.scalar(text(f"SELECT count(*) FROM {table}")) or 0)

    async def counts(self) -> list[int]:
        """How many posts, wakes and read positions are stored."""
        tables = ("squad_posts", "squad_wakes", "squad_readers")
        return [await self.count(table) for table in tables]


@pytest.fixture
def box(engine: AsyncEngine) -> Box:
    return Box(make_session_factory(engine))


@pytest.fixture
async def squad(box: Box) -> Squad:
    """``site``: web:lead over web:a and web:b, with session rows."""
    for thread in (LEAD, A, B):
        await box.mail.ensure_session(thread, "web")
    squad = await box.squads.insert("site", LEAD, made=False)
    await box.squads.add_member(squad.id, A, made=False)
    await box.squads.add_member(squad.id, B, made=False)
    return squad


async def test_each_reader_gets_a_post_once_under_its_own_label(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=LEAD, a="lead")
    await box.post(squad, "p-2", author=A, lead="peer")
    assert await box.unread(A) == [("p-1", "lead")]  # never its own
    assert await box.unread(B) == [("p-1", "peer"), ("p-2", "peer")]
    assert await box.unread(LEAD) == [("p-2", "peer")]
    assert await box.unread("web:out") == []
    await box.read(B, "p-1")
    assert await box.unread(B) == [("p-2", "peer")]
    assert await box.unread(A) == [("p-1", "lead")]


async def test_the_owners_post_reaches_everyone(box: Box, squad: Squad) -> None:
    await box.post(squad, "p-1", author=None, label="owner", lead="owner")
    for thread in (LEAD, A, B):
        assert await box.unread(thread) == [("p-1", "owner")]


async def test_posts_and_mail_come_back_in_one_order(box: Box, squad: Squad) -> None:
    await box.post(squad, "p-1", author=LEAD)
    await box.mail.save_mail(
        PeerMessageRow(
            id="m-1",
            sender=B,
            recipient=A,
            text="x",
            sender_label="peer",
            created_at=1.5,
        )
    )
    await box.post(squad, "p-2", author=LEAD)
    assert [key for key, _ in await box.unread(A)] == ["p-1", "m-1", "p-2"]


async def test_only_a_post_that_mentions_a_thread_owes_it_a_turn(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=A, lead="peer")
    assert await box.mail.owes_wake(LEAD)
    assert not await box.mail.owes_wake(B)
    assert await box.mail.unread_threads() == [(LEAD, "web")]
    await box.read(LEAD, "p-1")
    assert not await box.mail.owes_wake(LEAD)
    assert await box.mail.unread_threads() == []


async def test_the_read_position_and_the_transcript_land_together_or_not_at_all(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=LEAD)
    async with box.factory() as db:
        await db.execute(
            text(
                "CREATE TRIGGER boom BEFORE UPDATE ON squad_readers "
                "BEGIN SELECT RAISE(ABORT, 'died'); END"
            )
        )
        await db.commit()
    with pytest.raises(Exception, match="died"):
        await box.read(A, "p-1")
    assert await box.mail.load(A) == []
    assert await box.unread(A) == [("p-1", "peer")]


async def test_read_instructions_include_posts_until_a_clear(
    box: Box, squad: Squad
) -> None:
    async def told(limit: int = 5) -> list[str]:
        return [row.id for row in await box.mail.read_mail(A, "lead", limit)]

    for n in range(1, 4):
        await box.post(squad, f"p-{n}", author=LEAD, a="lead")
    await box.post(squad, "p-4", author=LEAD)  # does not mention it
    assert await told() == []
    await box.read(A, "p-1", "p-2", "p-3", "p-4")
    assert await told() == ["p-1", "p-2", "p-3"]
    assert await told(2) == ["p-2", "p-3"]
    await box.mail.shorten(A, [], tail=0)
    assert await told(2) == ["p-2", "p-3"] and await box.unread(A) == []
    await box.post(squad, "p-5", author=LEAD, a="lead")
    await box.mail.clear(A)
    assert await told() == [] and await box.unread(A) == [("p-5", "lead")]


async def test_a_late_joiner_sees_recent_posts_and_owes_no_turn(
    box: Box, squad: Squad
) -> None:
    for n in range(RECENT_POSTS + 3):
        await box.post(squad, f"p-{n}", author=LEAD, a="lead")
    await box.squads.add_member(squad.id, "web:late", made=False)
    seen = [key for key, _ in await box.unread("web:late")]
    assert seen == [f"p-{n}" for n in range(3, RECENT_POSTS + 3)]
    assert not await box.mail.owes_wake("web:late")


async def test_a_new_leader_from_outside_takes_a_seat_and_the_old_one_gives_it_up(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=A, lead="peer")
    await box.squads.set_leader(squad, "web:new", made=False, demote=False)
    assert await box.unread("web:new") == [("p-1", "peer")]
    assert await box.unread(LEAD) == [] and not await box.mail.owes_wake(LEAD)


async def test_a_swap_of_leader_and_member_keeps_both_read_positions(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=B, lead="peer")
    await box.read(A, "p-1")
    await box.squads.set_leader(squad, A, made=False, demote=True)
    assert await box.unread(A) == []
    assert await box.unread(LEAD) == [("p-1", "peer")]


async def test_leaving_drops_the_threads_position_and_wakes(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=LEAD, a="lead", b="lead")
    await box.squads.remove(A)
    assert await box.unread(A) == [] and not await box.mail.owes_wake(A)
    assert await box.counts() == [1, 1, 2]


@pytest.mark.parametrize("route", ["delete", "last member leaves", "sessions deleted"])
async def test_a_deleted_squads_board_is_not_the_next_ones(
    box: Box, squad: Squad, route: str
) -> None:
    await box.post(squad, "p-1", author=LEAD, a="lead")
    if route == "delete":
        await box.squads.delete(squad.id)
    else:
        for thread in (A, B):
            if route == "last member leaves":
                await box.squads.remove(thread)
            else:
                await box.mail.delete_session(thread)
    assert await box.counts() == [0, 0, 0]
    again = await box.squads.insert("next", LEAD, made=False)
    assert again.id == squad.id  # SQLite hands the row id on
    assert await box.unread(LEAD) == []
    assert await box.board.page(again.id, 10) == []


async def test_pages_go_back_in_time_and_stay_on_their_own_board(
    box: Box, squad: Squad
) -> None:
    async def page(limit: int, before: str | None = None) -> list[str] | None:
        rows = await box.board.page(squad.id, limit, before)
        return None if rows is None else [row.key for row in rows]

    other = await box.squads.insert("shop", "web:boss", made=False)
    for n in range(5):
        await box.post(squad, f"p-{n}")
        await box.post(other, f"q-{n}")
    assert await page(2) == ["p-3", "p-4"]
    assert await page(2, "p-3") == ["p-1", "p-2"]
    assert await page(2, "p-0") == []
    assert await page(2, "q-3") is None and await page(2, "p-nope") is None


async def test_reading_another_squads_post_moves_nothing(
    box: Box, squad: Squad
) -> None:
    other = await box.squads.insert("shop", "web:boss", made=False)
    await box.post(squad, "p-1", author=LEAD)
    await box.post(other, "q-1")
    await box.read(A, "q-1")
    assert await box.unread(A) == [("p-1", "peer")]


async def test_each_post_notifies_once_after_it_commits(engine: AsyncEngine) -> None:
    seen: list[int] = []
    factory = make_session_factory(engine)
    squad = await SquadStore(factory).insert("site", "web:lead", made=False)
    store = BoardStore(factory, lambda: seen.append(0))
    row = SquadPostRow(
        key="p-1",
        squad_id=squad.id,
        author=None,
        label="owner",
        text="hi",
        created_at=1.0,
    )
    await store.insert(row, {})
    assert seen == [0]


async def test_turning_members_talk_off_passes_every_unread_post_for_good(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=B, a="peer", lead="peer")
    await box.post(squad, "p-2", author=None, b="owner")
    await box.squads.set_members_talk(squad.id, False)
    assert await box.mail.unread_threads() == []
    await box.squads.set_members_talk(squad.id, True)
    for thread in (LEAD, A, B):
        assert await box.unread(thread) == []
    # Never delivered, so never read back as something the thread was told.
    assert await box.mail.read_mail(A, "peer", 10) == []
    await box.post(squad, "p-3", author=LEAD)
    assert [key for key, _ in await box.unread(A)] == ["p-3"]


async def test_a_session_joining_while_members_talk_is_off_gets_no_old_posts(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=B)
    await box.squads.set_members_talk(squad.id, False)
    await box.mail.ensure_session("web:c", "web")
    await box.squads.add_member(squad.id, "web:c", made=False)
    await box.squads.set_members_talk(squad.id, True)
    assert await box.unread("web:c") == []


async def test_turning_members_talk_off_drops_mail_and_asks_between_members_only(
    box: Box, squad: Squad
) -> None:
    for id_, sender, recipient, asks in (
        ("m-1", B, A, True),
        ("m-2", LEAD, A, True),
        ("m-3", A, B, False),
        ("m-4", A, LEAD, False),
        ("m-5", B, A, True),
    ):
        await box.mail.save_mail(
            PeerMessageRow(
                id=id_,
                sender=sender,
                recipient=recipient,
                text="x",
                sender_label="peer",
                created_at=1.5,
                tell_on_stop=asks,
            )
        )
    await box.read(A, "m-5")  # a sibling's ask that had already arrived
    await box.squads.set_members_talk(squad.id, False)
    await box.squads.set_members_talk(squad.id, True)
    assert [key for key, _ in await box.unread(A)] == ["m-2"]
    assert await box.unread(B) == []
    assert [key for key, _ in await box.unread(LEAD)] == ["m-4"]
    # Only the leader's ask of web:a stands.
    await box.read(A, "m-2")
    assert [ask.sender for ask in await box.mail.watchers(A)] == [LEAD]


def _mail(id_: str, sender: str, recipient: str, label: str) -> PeerMessageRow:
    # A stop or finish notice is marked with the squad it is news of.
    return PeerMessageRow(
        id=id_,
        sender=sender,
        recipient=recipient,
        text="x",
        sender_label=label,
        squad_key="1@x" if "(" in sender else None,
        created_at=1.5,
    )


async def test_turning_members_talk_off_drops_a_siblings_words_sent_as_chiefs(
    box: Box, squad: Squad
) -> None:
    for mail in (
        _mail("m-1", "chief", A, "peer"),  # a sibling's task result, or its stop
        _mail("m-2", "chief", A, "system"),
        _mail("m-3", f"{B} (finished)", A, "peer"),
        _mail("m-4", "chief", LEAD, "peer"),
    ):
        await box.mail.save_mail(mail)
    await box.squads.set_members_talk(squad.id, False)
    assert [key for key, _ in await box.unread(A)] == ["m-2"]
    assert [key for key, _ in await box.unread(LEAD)] == ["m-4"]


async def test_a_leader_made_a_member_while_talk_is_off_keeps_no_member_mail(
    box: Box, squad: Squad
) -> None:
    await box.squads.set_members_talk(squad.id, False)
    await box.mail.save_mail(_mail("m-1", B, LEAD, "peer"))
    await box.mail.save_mail(_mail("m-2", f"{B} (quiet)", LEAD, "peer"))
    [stored] = await box.squads.all()
    await box.squads.set_leader(stored, A, made=False, demote=True)
    assert await box.unread(LEAD) == []


async def test_a_session_joining_while_talk_is_off_keeps_no_member_mail(
    box: Box, squad: Squad
) -> None:
    await box.squads.set_members_talk(squad.id, False)
    await box.mail.ensure_session("web:c", "web")
    await box.mail.save_mail(_mail("m-1", B, "web:c", "peer"))
    await box.squads.add_member(squad.id, "web:c", made=False)
    assert await box.unread("web:c") == []


async def test_a_sessions_post_is_news_to_the_owner_until_read(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1", author=None, label="owner")
    assert await box.board.owner_unread() == set()  # its own words are no news
    await box.post(squad, "p-2")
    await box.post(squad, "p-3")
    assert await box.board.owner_unread() == {squad.id}
    await box.board.set_owner_read(squad.id, "p-2")
    assert await box.board.owner_unread() == {squad.id}
    await box.board.set_owner_read(squad.id, "p-3")
    await box.board.set_owner_read(squad.id, "p-1")  # never back
    assert await box.board.owner_unread() == set()


async def test_the_owners_mark_tells_only_when_it_passes_news(
    box: Box, squad: Squad
) -> None:
    told: list[None] = []
    board = BoardStore(box.factory, lambda: told.append(None))
    await box.post(squad, "p-1")
    await board.set_owner_read(squad.id, "p-1")
    assert len(told) == 1
    await box.post(squad, "p-2", author=None, label="owner")
    await board.set_owner_read(squad.id, "p-2")
    await board.set_owner_read(squad.id, "p-1")
    assert len(told) == 1


async def test_a_post_of_another_squad_moves_no_mark(box: Box, squad: Squad) -> None:
    await box.mail.ensure_session("web:lead2", "web")
    other = await box.squads.insert("docs", "web:lead2", made=False)
    await box.post(squad, "p-1")
    await box.post(other, "p-2", author="web:lead2")
    await box.board.set_owner_read(squad.id, "p-2")
    await box.board.set_owner_read(squad.id, "p-none")
    assert await box.board.owner_unread() == {squad.id, other.id}


async def test_a_boot_starts_a_missing_mark_at_the_newest_post(
    box: Box, squad: Squad
) -> None:
    await box.post(squad, "p-1")
    async with box.factory() as db:  # as on a database from before the mark
        await db.execute(text("UPDATE squads SET owner_read = NULL"))
        await db.commit()
    await box.mail.start_read_marks()
    assert await box.board.owner_unread() == set()
    await box.post(squad, "p-2")
    assert await box.board.owner_unread() == {squad.id}
    await box.mail.start_read_marks()  # a mark that is set stays
    assert await box.board.owner_unread() == {squad.id}
