import json
import logging
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from chief.contacts import Roster
from tests.fakes import typesafe_stub
from tests.monitors.test_monitors import STRANGER, URGENT, Rig, ts_reply


def test_roster_maps_handles_case_insensitively(tmp_path: Path) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_text('"+15550001111": Brady\n"A@B.com": Henry\n')
    roster = Roster(path)
    assert roster.name_for("+15550001111") == "Brady"
    assert roster.name_for("a@b.com") == "Henry"
    assert roster.name_for("+19999999999") is None


def test_missing_or_bad_roster_is_empty(tmp_path: Path) -> None:
    assert Roster(tmp_path / "nope.yaml").name_for("+1") is None
    bad = tmp_path / "bad.yaml"
    bad.write_text("- just\n- a list\n")
    assert Roster(bad).name_for("just") is None


def test_names_for_reads_the_file_once_and_keys_by_the_handle_given(
    tmp_path: Path,
) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_text('"+15550001111": Brady\n"A@B.com": Henry\n')
    roster = Roster(path)
    found = roster.names_for(["+15550001111", "a@b.com", "+19999999999", ""])
    assert found == {"+15550001111": "Brady", "a@b.com": "Henry"}


def test_a_non_utf8_or_bad_roster_is_empty_not_an_error(tmp_path: Path) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_bytes('"+15550001111": Br\xe1dy\n'.encode("latin-1"))
    assert Roster(path).names_for(["+15550001111"]) == {}
    path.write_text('"+15550001111": 2026-02-30\n')  # a date that is not one
    assert Roster(path).name_for("+15550001111") is None


def test_a_broken_roster_warns_once_until_it_was_readable_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "contacts.yaml"
    roster = Roster(path)

    def warnings_after_two_reads(text: str) -> int:
        path.write_text(text)
        caplog.clear()
        roster.name_for("+15550001111")
        roster.name_for("+15550001111")
        assert all(r.exc_info is None for r in caplog.records)
        return len(caplog.records)

    with caplog.at_level(logging.WARNING, logger="chief.contacts"):
        assert warnings_after_two_reads("{broken") == 1
        assert warnings_after_two_reads("[broken") == 0
        assert warnings_after_two_reads('"+15550001111": Brady\n') == 0
        assert warnings_after_two_reads("{broken") == 1


def test_unquoted_phone_key_still_matches(tmp_path: Path) -> None:
    # YAML reads an unquoted +1555... key as an int, dropping the "+".
    path = tmp_path / "contacts.yaml"
    path.write_text("+15550001111: Brady\n")
    roster = Roster(path)
    assert roster.name_for("+15550001111") == "Brady"
    assert roster.name_for("15550001111") == "Brady"


@pytest.mark.parametrize(
    ("score", "line"),
    [(0.05, 'Brady: "urgent hi"'), (0.96, "Brady: [text withheld]")],
    ids=["shown", "withheld"],
)
async def test_a_wake_names_the_speaker(
    engine: AsyncEngine, tmp_path: Path, score: float, line: str
) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_text(json.dumps({STRANGER: "Brady Smith"}))
    client, _ = typesafe_stub(ts_reply(score))
    rig = Rig(engine)
    rig.start(typesafe=client, screened=True, roster=Roster(path))
    await rig.add(URGENT)
    await rig.hears("urgent hi")
    text = rig.wakes[0].text
    assert line in text
    assert ("urgent hi" in text) is (score == 0.05)
    assert STRANGER in text, "the raw handle stays one glance away"


def test_a_name_finds_every_handle_it_is_given_to(tmp_path: Path) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_text('+15550001111: Mia  Lee\n"mia@example.com": mia lee\n"+1": Bo\n')
    roster = Roster(path)
    assert roster.handles_named(" MIA lee ") == ["+15550001111", "mia@example.com"]
    assert roster.handles_named("nobody") == []


@pytest.mark.parametrize(
    "before",
    [
        None,
        "",
        "{}\n",
        "# people\n",
        "# people\n+15550002222: Bo  # a friend",
        '"+15550002222": "Bo"\n',
    ],
)
def test_adding_a_contact_keeps_the_rest_and_can_be_undone(
    tmp_path: Path, before: str | None
) -> None:
    path = tmp_path / "contacts.yaml"
    if before is not None:
        path.write_text(before)
    roster = Roster(path)
    known = roster.names_for(["+15550002222"])
    roster.add("+15550001111", 'Mia "M" 🌸: #1')
    text = path.read_text(encoding="utf-8")
    assert roster.name_for("+15550001111") == 'Mia "M" 🌸: #1'
    assert roster.handles_named('Mia "M" 🌸: #1') == ["+15550001111"]
    if before and "#" in before:
        assert before.strip() in text
    roster.remove("+15550001111", 'Mia "M" 🌸: #1')
    assert roster.name_for("+15550001111") is None
    assert roster.names_for(["+15550002222"]) == known


@pytest.mark.parametrize("bad", ["a: [", "- just\n- a list\n", "{a: b}\n"])
def test_a_file_that_cannot_take_a_line_is_left_alone(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "contacts.yaml"
    path.write_text(bad)
    with pytest.raises(OSError, match="contacts.yaml"):
        Roster(path).add("+15550001111", "Mia")
    assert path.read_text() == bad


def test_a_line_the_owner_changed_meanwhile_is_not_removed(tmp_path: Path) -> None:
    path = tmp_path / "contacts.yaml"
    roster = Roster(path)
    roster.add("+15550001111", "Mia")
    path.write_text('"+15550001111": "Mia Lee"\n')
    with pytest.raises(OSError, match="changed"):
        roster.remove("+15550001111", "Mia")
    assert roster.name_for("+15550001111") == "Mia Lee"


def test_a_linked_roster_is_neither_read_nor_written(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text('"+15550001111": "Mia"\n')
    path = tmp_path / "contacts.yaml"
    path.symlink_to(other)
    roster = Roster(path)

    assert roster.name_for("+15550001111") is None
    assert roster.handles_named("Mia") == []
    with pytest.raises(OSError):
        roster.add("+15550002222", "Bo")
    with pytest.raises(OSError):
        roster.remove("+15550001111", "Mia")
    assert other.read_text() == '"+15550001111": "Mia"\n' and path.is_symlink()
