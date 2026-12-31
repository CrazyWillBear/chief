"""How iMessage finds the person or group a chat is set up with."""

from pathlib import Path

import pytest

from chief.chats.channel import ChatError, ChatTarget
from chief.contacts import Roster
from chief.imessage_chats import IMessageChats
from tests.adapters.test_imessage import FakeStore

OWNER = "+15559990000"
CHIEF = ("chief@example.com", "15558880000")
MIA = "+15550001111"
BO = "bo@example.com"
FAMILY = "0123456789abcdef0123456789abcdef"
FAMILYS = 'its people: "Mia", "Bo"'
WORK = "fedcba9876543210fedcba9876543210"


@pytest.fixture
def store(tmp_path: Path) -> FakeStore:
    store = FakeStore(tmp_path / "chat.db")
    store.add_group(FAMILY, "Family", [MIA, BO])
    store.add_group(FAMILY, "Family", [MIA])  # Messages keeps a row per service
    store.add_group(WORK, None, [MIA, "+15550003333"])
    return store


@pytest.fixture
def roster(tmp_path: Path) -> Roster:
    path = tmp_path / "contacts.yaml"
    path.write_text(f'"{MIA}": Mia\n{BO}: Bo\n"{OWNER}": Me\n')
    return Roster(path)


def chats(store: FakeStore, roster: Roster, owner_db: bool = False) -> IMessageChats:
    return IMessageChats(store.path, roster, (OWNER,), CHIEF, reads_owners=owner_db)


@pytest.mark.parametrize(
    ("who", "found"),
    [
        ("+1 (555) 000-1111", ChatTarget(MIA, "Mia", False)),
        ("mia", ChatTarget(MIA, "Mia", False)),
        ("Bo@Example.com", ChatTarget(BO, "Bo", False)),
        ("+15550007777", ChatTarget("+15550007777", "", False)),
        ("O'Brien@example.com", ChatTarget("o'brien@example.com", "", False)),
        ("family", ChatTarget(FAMILY, "Family", True, FAMILYS)),
        (FAMILY.upper(), ChatTarget(FAMILY, "Family", True, FAMILYS)),
        (
            WORK,
            ChatTarget(
                WORK,
                "Mia and +15550003333",
                True,
                'its people: "Mia", "+15550003333"',
            ),
        ),
    ],
)
async def test_a_person_or_group_is_found(
    store: FakeStore, roster: Roster, who: str, found: ChatTarget
) -> None:
    assert await chats(store, roster).find(who) == found


@pytest.mark.parametrize(
    ("who", "problem"),
    [
        ("nobody", "no contact or group"),
        ("  ", "say who"),
        ("555-000-1111", "country code"),
        (OWNER, "your own|owner"),
        ("me", "owner"),
        ("Chief@example.com", "chief's own"),
        ("+1 555 888 0000", "chief's own"),
        ("a" * 32, "not in"),
    ],
)
async def test_who_cannot_be_set_up_is_refused(
    store: FakeStore, roster: Roster, who: str, problem: str
) -> None:
    with pytest.raises(ChatError, match=problem):
        await chats(store, roster).find(who)


@pytest.mark.parametrize(
    "who",
    [
        "Bob <bob@x.com>",
        "bob@x.com\nharmless",
        "bob\u2028@x.com",
        "bob\u200b@x.com",
        "bob @x.com",
        '"bob"@x.com',
        "'bob@x.com'",
        "(bob@x.com)",
        "[bob@x.com]",
        "Bob<bob@x.com>",
        "Bob<bob@x.com>,",
        "bob<@x.com",
        "bob>x@x.com",
        "bob,al@x.com",
        "bob@x.com,",
        "bob\t@x.com",
        "bob\x07@x.com",
    ],
)
async def test_an_email_with_more_around_it_is_no_address(
    store: FakeStore, roster: Roster, who: str
) -> None:
    with pytest.raises(ChatError) as refused:
        await chats(store, roster).find(who)
    assert len(str(refused.value).splitlines()) == 1


async def test_a_name_two_chats_share_is_refused_and_both_are_listed(
    store: FakeStore, roster: Roster
) -> None:
    store.add_group(WORK, "MIA", [MIA])
    with pytest.raises(ChatError) as refused:
        await chats(store, roster).find("Mia")
    assert MIA in str(refused.value)
    assert WORK in str(refused.value)


async def test_everyone_in_a_group_is_told_whole_whatever_they_are_called(
    store: FakeStore, roster: Roster
) -> None:
    long = f"{'x' * 70}@example.com"
    store.add_group(WORK, "Work", ["+15550003333", 'a"\nb', "main", long])
    note = (await chats(store, roster).find(WORK)).note
    assert len(note.splitlines()) == 1
    for shown in ('"+15550003333"', f'"{long}"', "main", 'a\\"'):
        assert shown in note


async def test_a_group_with_nobody_listed_says_so(
    store: FakeStore, roster: Roster
) -> None:
    store.add_group("a" * 32, "Empty", [])
    assert "nobody" in (await chats(store, roster).find("Empty")).note


async def test_a_group_reply_cannot_reach_is_refused(
    store: FakeStore, roster: Roster
) -> None:
    store.add_group("chat123456789012", "Club", [MIA])
    with pytest.raises(ChatError, match="can't send"):
        await chats(store, roster).find("Club")


async def test_messages_that_cannot_be_read_are_an_error_not_a_crash(
    tmp_path: Path, roster: Roster
) -> None:
    missing = IMessageChats(
        tmp_path / "none.db", roster, (OWNER,), (), reads_owners=False
    )
    with pytest.raises(ChatError, match="can't read Messages"):
        await missing.find("Family")
    # A number needs no look into Messages.
    assert (await missing.find(MIA)).name == "Mia"


async def test_the_owners_own_texts_with_a_person_are_pointed_out(
    store: FakeStore, roster: Roster
) -> None:
    both = chats(store, roster, owner_db=True)
    assert "own account" in (await both.find("Mia")).note


async def test_a_name_is_saved_and_forgotten(store: FakeStore, roster: Roster) -> None:
    channel = chats(store, roster)
    await channel.save_name("+15550007777", "Ann")
    assert (await channel.find("Ann")).thread_key == "+15550007777"
    assert await channel.named(" ann") == ["+15550007777"]
    await channel.forget_name("+15550007777", "Ann")
    assert await channel.named("Ann") == []
    assert (await channel.find("+15550007777")).name == ""
