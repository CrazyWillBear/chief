import json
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
