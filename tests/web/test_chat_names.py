"""The labels the web page shows for iMessage chats: a group's Messages name or its
people, and a one-to-one chat's contact name, read fresh on each call."""

import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from chief.contacts import Roster
from chief.web.chat_names import ChatNames
from tests.adapters.test_imessage import FakeStore

ANA, BEN, CY = "+15550000001", "+15550000002", "+15550000003"
UNLISTED = "+15550009999"
CONTACTS = f'"{ANA}": Ana\n"{BEN}": Ben\n"{CY}": Cy\n'
GROUP = "chat123456789"  # a real group id's shape: no label unless a store holds it


def roster(tmp_path: Path, text: str = CONTACTS) -> Roster:
    path = tmp_path / "contacts.yaml"
    path.write_text(text)
    return Roster(path)


@pytest.fixture
def db(tmp_path: Path) -> FakeStore:
    return FakeStore(tmp_path / "chat.db")


def test_a_named_group_shows_its_name_marked_as_a_group(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat1", "Family", [ANA, BEN])
    cn = ChatNames([db.path], roster(tmp_path))
    assert cn.names(["chat1"]) == {"chat1": "Group: Family"}


def test_a_group_named_main_cannot_pass_as_main(tmp_path: Path, db: FakeStore) -> None:
    db.add_group("chat2", "Main", [ANA])
    assert ChatNames([db.path], roster(tmp_path)).names(["chat2"]) == {
        "chat2": "Group: Main"
    }


@pytest.mark.parametrize(
    ("handles", "label"),
    [
        ([ANA], "Group: Ana"),
        ([ANA, BEN], "Ana and Ben"),
        ([ANA, BEN, CY], "Ana, Ben and Cy"),
        ([ANA, BEN, CY, UNLISTED], "Ana, Ben and 2 more"),
        ([UNLISTED, ANA], "Ana and " + UNLISTED),
    ],
    ids=["one", "two", "three", "four", "contact-named-first"],
)
def test_an_unnamed_group_shows_its_people_shortened(
    tmp_path: Path, db: FakeStore, handles: list[str], label: str
) -> None:
    db.add_group("chat3", None, handles)
    cn = ChatNames([db.path], roster(tmp_path))
    assert cn.names(["chat3"]) == {"chat3": label}


def test_an_unnamed_group_with_no_people_has_no_label(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat4", None, [])
    assert ChatNames([db.path], roster(tmp_path)).names(["chat4"]) == {}


def test_a_group_name_is_cleaned_and_cut_and_a_blank_one_falls_back_to_people(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat5", "Hi\u202e\nthere\u200b", [])
    db.add_group("chat6", "x" * 200, [])
    db.add_group("chat7", "\u200b", [ANA, BEN])
    db.add_group("chat14", "Fam\U0001f468\u200d\U0001f469", [])
    cn = ChatNames([db.path], roster(tmp_path))
    assert cn.names(["chat5", "chat6", "chat7", "chat14"]) == {
        "chat5": "Group: Hi there",
        "chat6": "Group: " + "x" * 59 + "\u2026",
        "chat7": "Ana and Ben",
        "chat14": "Group: Fam\U0001f468\u200d\U0001f469",
    }


BLANKS = "\u3164\u2800\u115f\u1160\uffa0\U0001d159"  # drawn as empty space


def test_blank_looking_characters_count_as_spaces(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat16", "Main" + BLANKS * 20 + "x", [])
    db.add_group("chat17", BLANKS, [ANA, BEN])
    text = f'"{ANA}": "{BLANKS}Main{BLANKS}"\n"{BEN}": "{BLANKS}"\n'
    cn = ChatNames([db.path], roster(tmp_path, text))
    assert cn.names(["chat16", "chat17", ANA, BEN, "\u3164"]) == {
        "chat16": "Group: Main x",
        "chat17": f"{ANA} and {BEN}",
    }


def test_a_one_to_one_chat_shows_the_contact_name_else_nothing_for_a_number(
    tmp_path: Path,
) -> None:
    cn = ChatNames([], roster(tmp_path))
    assert cn.names([ANA, UNLISTED, "a@b.com"]) == {ANA: "Ana"}


def test_an_sms_sender_id_is_marked_so_it_cannot_read_as_main(tmp_path: Path) -> None:
    cn = ChatNames([], roster(tmp_path))
    assert cn.names(["Main", "Amazon"]) == {
        "Main": "SMS: Main",
        "Amazon": "SMS: Amazon",
    }


def test_a_contact_named_blank_or_main_counts_as_absent(tmp_path: Path) -> None:
    text = f'"{ANA}": "Ma\u200bin"\n"{BEN}": "\u200b"\nAmazon: " New  chat "\n'
    cn = ChatNames([], roster(tmp_path, text))
    assert cn.names([ANA, BEN, "Amazon"]) == {"Amazon": "SMS: Amazon"}


def test_a_contact_named_main_behind_a_joiner_or_a_mark_counts_as_absent(
    tmp_path: Path,
) -> None:
    text = f'"{ANA}": "Ma\u200din"\n"{BEN}": "Ma\ufe0fin"\n'
    assert ChatNames([], roster(tmp_path, text)).names([ANA, BEN]) == {}


def test_a_group_named_only_a_joiner_falls_back_to_its_people(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat15", "\u200d", [ANA, BEN])
    assert ChatNames([db.path], roster(tmp_path)).names(["chat15"]) == {
        "chat15": "Ana and Ben"
    }


def test_a_missing_chat_db_still_gives_contact_names(tmp_path: Path) -> None:
    cn = ChatNames([tmp_path / "missing.db"], roster(tmp_path))
    assert cn.names([GROUP, ANA]) == {ANA: "Ana"}


def test_a_corrupt_chat_db_never_raises_and_warns_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "chat.db"
    bad.write_bytes(b"not a database" * 100)
    cn = ChatNames([bad], roster(tmp_path))
    with caplog.at_level(logging.WARNING, logger="chief.web.chat_names"):
        assert cn.names([ANA, GROUP]) == {ANA: "Ana"}
        assert cn.names([ANA]) == {ANA: "Ana"}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(bad) in warnings[0].getMessage()


def test_a_later_store_names_a_group_the_first_lacks(tmp_path: Path) -> None:
    first = FakeStore(tmp_path / "a.db")
    second = FakeStore(tmp_path / "b.db")
    second.add_group("chat10", "Team", [ANA])
    cn = ChatNames([first.path, second.path], roster(tmp_path))
    assert cn.names(["chat10"]) == {"chat10": "Group: Team"}


def test_the_first_store_names_a_group_both_hold(tmp_path: Path) -> None:
    first = FakeStore(tmp_path / "a.db")
    second = FakeStore(tmp_path / "b.db")
    first.add_group("chat11", "Chief's", [ANA])
    second.add_group("chat11", "Owner's", [ANA])
    cn = ChatNames([first.path, second.path], roster(tmp_path))
    assert cn.names(["chat11"]) == {"chat11": "Group: Chief's"}


def test_a_renamed_group_and_an_edited_contacts_file_show_on_the_next_call(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat12", "Old", [ANA])
    contacts = tmp_path / "contacts.yaml"
    contacts.write_text(f'"{ANA}": Ana\n')
    cn = ChatNames([db.path], Roster(contacts))
    assert cn.names(["chat12", ANA]) == {"chat12": "Group: Old", ANA: "Ana"}
    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "UPDATE chat SET display_name = 'New' WHERE chat_identifier = ?",
            ("chat12",),
        )
    contacts.write_text(f'"{ANA}": Anna\n')
    assert cn.names(["chat12", ANA]) == {"chat12": "Group: New", ANA: "Anna"}


def test_a_locked_chat_db_keeps_the_last_names_without_a_long_wait(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group("chat18", "Old", [ANA])
    cn = ChatNames([db.path], roster(tmp_path))
    assert cn.names(["chat18"]) == {"chat18": "Group: Old"}
    with closing(sqlite3.connect(db.path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE chat SET display_name = 'New'")
        started = time.monotonic()
        assert cn.names(["chat18", GROUP]) == {"chat18": "Group: Old"}
        assert time.monotonic() - started < 2  # sqlite's own wait is 5 seconds
        writer.commit()
    assert cn.names(["chat18"]) == {"chat18": "Group: New"}


def test_a_chat_db_gone_bad_does_not_keep_the_last_names(
    tmp_path: Path, db: FakeStore
) -> None:
    db.add_group(GROUP, "Old", [ANA])
    cn = ChatNames([db.path], roster(tmp_path))
    assert cn.names([GROUP]) == {GROUP: "Group: Old"}
    db.path.write_bytes(b"not a database" * 100)
    assert cn.names([GROUP]) == {}
