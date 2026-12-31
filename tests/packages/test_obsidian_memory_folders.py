"""The folder each chat with other people has in the vault, and which it may not."""

import logging
import os
from pathlib import Path

import pytest
import yaml
from chief_obsidian_memory.folders import (
    ChatFolders,
    FolderError,
    folder_problem,
    open_folder,
    planned_folder,
    tie,
    tie_folder,
)

MIA, BEN = "+15550003333", "ben@example.com"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    return root


def _folders(tmp_path: Path, ties: object = None) -> ChatFolders:
    config = tmp_path / "config.yaml"
    block = {} if ties is None else {"chat_folders": ties}
    config.write_text(yaml.safe_dump({"obsidian_memory": block}))
    return ChatFolders(config)


@pytest.mark.parametrize(
    "folder",
    [
        "",
        ".",
        "/",
        "/etc",
        "..",
        "../out",
        "people/../..",
        "people//Mia",
        "people/Mia/",
        "people/.hidden",
        "people\\Mia",
        "people/M\nia",
        7,
        None,
    ],
)
def test_a_folder_that_is_not_plainly_inside_the_vault_is_refused(
    folder: object,
) -> None:
    assert folder_problem(folder, []) is not None


@pytest.mark.parametrize(
    "other",
    ["people/Mia", "people/mia", "people/Mia/more", "people", "PEOPLE/MIA/x"],
)
def test_a_folder_shared_with_another_chat_is_refused(other: str) -> None:
    assert folder_problem("people/Mia", [other]) is not None


def test_two_spellings_of_one_accented_name_are_the_same_folder() -> None:
    assert folder_problem("people/Ren\u00e9", ["people/Rene\u0301"]) is not None


def test_a_folder_that_only_starts_like_another_is_fine() -> None:
    assert folder_problem("people/Mia", ["people/Mia 2", "people/Mi"]) is None


def test_a_refused_tie_gives_no_folder_but_still_counts_as_a_chats(
    tmp_path: Path, vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ties = {MIA: "people/Mia", BEN: "people/Mia/Ben", 15550001: "people/Cy"}
    folders = _folders(tmp_path, ties)
    with caplog.at_level(logging.ERROR):
        assert folders.of(MIA, vault) is None
        assert folders.of(BEN, vault) is None
    assert folders.of("15550001", vault) is None
    assert "15550001" in caplog.text
    (vault / "people").mkdir()
    (vault / "people/Cyril.md").write_text("x")
    keeper = folders.keeper(vault)
    assert keeper("people/mia/a.md") == "people/Mia"
    assert keeper("people/Cy/a.md") == "people/Cy"
    assert keeper("people/Cyril.md") is None


def test_a_link_does_not_hide_that_a_note_is_a_chats(
    tmp_path: Path, vault: Path
) -> None:
    (vault / "people/Mia").mkdir(parents=True)
    (vault / "people/Mia/a.md").write_text("x")
    (vault / "mine.md").symlink_to(vault / "people/Mia/a.md")
    (vault / "real").mkdir()
    (vault / "real/b.md").write_text("x")
    (vault / "people/Ben").symlink_to(vault / "real")
    ties = {MIA: "people/Mia", BEN: "people/Ben", "cli:root": "."}
    keeper = _folders(tmp_path, ties).keeper(vault)
    assert keeper("mine.md") == "people/Mia"
    assert keeper("real/b.md") == "people/Ben"
    (vault / "inbox").mkdir()
    (vault / "inbox/c.md").write_text("x")
    assert keeper("inbox/c.md") is None


@pytest.mark.parametrize("linked", ["people/Mia", "people"])
def test_a_folder_behind_a_link_is_not_usable(
    tmp_path: Path, vault: Path, caplog: pytest.LogCaptureFixture, linked: str
) -> None:
    (vault / "other/Mia").mkdir(parents=True)
    (vault / linked).parent.mkdir(exist_ok=True)
    target = "other" if linked == "people" else "other/Mia"
    (vault / linked).symlink_to(vault / target)
    folders = _folders(tmp_path, {MIA: "people/Mia"})
    with caplog.at_level(logging.ERROR):
        assert folders.of(MIA, vault) is None
        assert folders.of(MIA, vault) is None
    assert caplog.text.count("a link") == 1
    # Still a chat's, so what is there never counts as the owner's.
    assert folders.keeper(vault)("other/Mia/a.md") == "people/Mia"
    (vault / "friends").symlink_to(vault / "other")
    with pytest.raises(FolderError, match="a link"):
        tie_folder(vault, folders, BEN, "friends/Ben")


def test_a_note_is_the_chats_whose_folder_it_is_in_as_written(
    tmp_path: Path, vault: Path
) -> None:
    (vault / "people/Ben").mkdir(parents=True)
    (vault / "people/Ann").symlink_to(vault / "people/Ben")
    keeper = _folders(tmp_path, {MIA: "people/Ann", BEN: "people/Ben"}).keeper(vault)
    assert keeper("people/Ben/a.md") == "people/Ben"


def test_a_changed_config_counts_at_once_and_a_broken_one_raises(
    tmp_path: Path, vault: Path
) -> None:
    folders = _folders(tmp_path)
    assert folders.of(MIA, vault) is None
    _folders(tmp_path, {MIA: "people/Mia"})
    assert folders.of(MIA, vault) == "people/Mia"
    (tmp_path / "config.yaml").unlink()
    assert folders.of(MIA, vault) is None
    (tmp_path / "config.yaml").write_text("a: [")
    with pytest.raises(FolderError):
        folders.of(MIA, vault)
    _folders(tmp_path, ["people/Mia"])
    with pytest.raises(FolderError):
        folders.of(MIA, vault)


def test_a_tie_makes_a_new_folder_and_is_kept_when_asked_again(
    tmp_path: Path, vault: Path
) -> None:
    folders = _folders(tmp_path)
    assert tie(vault, folders, MIA, "Mia") == "people/Mia"
    assert (vault / "people/Mia").is_dir()
    assert folders.of(MIA, vault) == "people/Mia"
    assert tie(vault, folders, MIA, "Mia Lee") == "people/Mia"
    assert tie(vault, folders, BEN, "mia") == "people/mia 2"
    assert folders.of(BEN, vault) == "people/mia 2"


def test_a_folder_that_is_there_already_is_never_picked(
    tmp_path: Path, vault: Path
) -> None:
    (vault / "people/Mia").mkdir(parents=True)
    folders = _folders(tmp_path, {BEN: "people/Mia 2"})
    assert planned_folder(vault, folders, "Mia") == ("people/Mia 3", "people/Mia")
    assert planned_folder(vault, folders, "Cy") == ("people/Cy", None)


@pytest.mark.parametrize(
    ("name", "folder"),
    [
        ("../../etc", "people/etc"),
        ("a/b\\c", "people/a b c"),
        ("  .hidden ", "people/hidden"),
        ("[[Boss]]\n", "people/Boss"),
        ("...", "people/chat"),
        ("x" * 300, "people/" + "x" * 50),
    ],
)
def test_a_name_of_other_peoples_making_is_made_plain(
    tmp_path: Path, vault: Path, name: str, folder: str
) -> None:
    picked, _ = planned_folder(vault, _folders(tmp_path), name)
    assert picked == folder
    assert folder_problem(picked, []) is None


def test_nothing_is_made_through_a_link(tmp_path: Path, vault: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "people").symlink_to(outside)
    with pytest.raises(FolderError):
        tie(vault, _folders(tmp_path), MIA, "Mia")
    with pytest.raises(OSError):
        open_folder(vault, "people/Mia", make=True).__enter__()
    assert list(outside.iterdir()) == []


def test_a_tie_that_can_not_be_saved_leaves_no_folder(
    tmp_path: Path, vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("chief_obsidian_memory.folders.merge_config", refuse)
    with pytest.raises(FolderError):
        tie(vault, _folders(tmp_path), MIA, "Mia")
    assert os.listdir(vault / "people") == []


def test_the_owner_can_tie_a_folder_that_is_there_unless_it_is_another_chats(
    tmp_path: Path, vault: Path
) -> None:
    folders = _folders(tmp_path, {MIA: "people/Mia"})
    tie_folder(vault, folders, BEN, "friends/Ben")
    tie_folder(vault, folders, MIA, "people/Mia Lee")
    assert folders.of(BEN, vault) == "friends/Ben"
    assert folders.of(MIA, vault) == "people/Mia Lee"
    with pytest.raises(FolderError):
        tie_folder(vault, folders, BEN, "people/mia lee")


def test_a_stamped_note_is_a_chats_wherever_it_is(tmp_path: Path, vault: Path) -> None:
    stamp = 'from_chat_with_someone_else: "Mia"'
    (vault / "people/Ben").mkdir(parents=True)
    for rel, text in (
        ("moved.md", f"---\n{stamp}\n---\nx\n"),
        ("edited.md", f"\ufeff---\r\ntags: [a]\r\n{stamp}\r\n---\r\nx\r\n"),
        ("people/Ben/a.md", f"---\n{stamp}\n---\nx\n"),
        ("quoted.md", f"---\ntags: [a]\n---\n{stamp}\n"),
        ("plain.md", f"{stamp}\n"),
    ):
        (vault / rel).write_bytes(text.encode())
    keeper = _folders(tmp_path, {BEN: "people/Ben"}).keeper(vault)
    # No chat's folder, so no chat's to read; and not the owner's own.
    assert keeper("moved.md") == ""
    assert keeper("edited.md") == ""
    # The tie still says who may read it.
    assert keeper("people/Ben/a.md") == "people/Ben"
    assert keeper("quoted.md") is None
    assert keeper("plain.md") is None


def test_a_note_that_is_gone_is_not_taken_for_the_owners(
    tmp_path: Path, vault: Path
) -> None:
    # The index may still hold its text, and nothing is left to read the stamp from.
    assert _folders(tmp_path).keeper(vault)("moved.md") == ""
