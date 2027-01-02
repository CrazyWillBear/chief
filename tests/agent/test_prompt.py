"""Base prompt loading and the per-turn owner-file readers."""

import os
from pathlib import Path

import pytest

from chief.agent.prompt import (
    DEFAULT_SYSTEM_PROMPT,
    HOOK_NOTE,
    boot_prompt,
    read_owner_file,
)
from chief.agent.timestamps import STAMP_NOTE
from chief.persistence.store import MessageStore


def test_read_owner_file_returns_stripped_text(tmp_path: Path) -> None:
    soul = tmp_path / "Soul.md"
    soul.write_text("\n# Soul\n\nI am candid.\n")
    assert read_owner_file(soul) == "# Soul\n\nI am candid."


def test_read_owner_file_absent_is_empty(tmp_path: Path) -> None:
    assert read_owner_file(tmp_path / "Soul.md") == ""


def test_read_owner_file_empty_file_is_empty(tmp_path: Path) -> None:
    soul = tmp_path / "Soul.md"
    soul.write_text("   \n")
    assert read_owner_file(soul) == ""


def test_read_owner_file_non_utf8_is_empty_not_crash(tmp_path: Path) -> None:
    # A hand-edited file with odd bytes must never crash the daemon at read.
    soul = tmp_path / "Soul.md"
    soul.write_bytes(b"\xff\xfe not valid utf-8 \x80")
    assert read_owner_file(soul) == ""


def test_read_owner_file_directory_is_empty_not_crash(tmp_path: Path) -> None:
    soul = tmp_path / "Soul.md"
    soul.mkdir()
    assert read_owner_file(soul) == ""


def test_default_prompt_teaches_verify_before_explain() -> None:
    # Anti-confabulation rule: check the mechanism (source, audit log) before
    # explaining a failure of chief's own tooling — never invent one.
    assert "verify the mechanism" in DEFAULT_SYSTEM_PROMPT


def test_the_stamp_note_says_the_stamp_is_host_added_and_not_to_be_written() -> None:
    # Messages arrive stamped by the host; the model must not echo the stamp
    # into its own replies (a transcript full of stamps invites imitating one).
    assert "host-added local-time stamp" in STAMP_NOTE
    assert "never write one yourself" in STAMP_NOTE


async def test_a_box_on_the_default_prompt_is_told_about_the_stamp_once(
    store: MessageStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no leftover data/system.md here

    prompt = await boot_prompt(store, "")

    assert prompt.startswith(DEFAULT_SYSTEM_PROMPT)
    assert prompt.count(STAMP_NOTE) == 1  # not also inside the default itself


async def test_only_a_fresh_install_is_asked_how_chief_should_be(
    store: MessageStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    fresh = await boot_prompt(store, "")
    await store.ensure_session("main", "web")
    upgraded = await boot_prompt(store, "")

    for part in ("how they would like you to be", "suggest_change"):
        assert part in fresh
        assert part not in upgraded


async def test_a_leftover_system_md_is_ignored_and_warned_about(
    store: MessageStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "system.md").write_text("You are a custom chief.")

    with caplog.at_level("WARNING", logger="chief.agent.prompt"):
        prompt = await boot_prompt(store, "\n\nSkills: none")

    assert "custom chief" not in prompt
    assert prompt.startswith(DEFAULT_SYSTEM_PROMPT)
    assert prompt.count(STAMP_NOTE) == 1
    assert prompt.index(STAMP_NOTE) < prompt.index(HOOK_NOTE)
    assert prompt.index(HOOK_NOTE) < prompt.index("Skills: none")
    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "ignored" in warning.getMessage()
    assert "Instructions.md" in warning.getMessage()


async def test_an_empty_system_md_is_not_warned_about(
    store: MessageStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "system.md").write_text("  \n")

    with caplog.at_level("WARNING", logger="chief.agent.prompt"):
        await boot_prompt(store, "")

    assert not caplog.records


async def test_an_unreadable_or_linked_system_md_never_stops_boot(
    store: MessageStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    (tmp_path / "data" / "system.md").symlink_to(secret)

    assert (await boot_prompt(store, "")).startswith(DEFAULT_SYSTEM_PROMPT)

    (tmp_path / "data" / "system.md").unlink()
    (tmp_path / "data" / "system.md").mkdir()  # a directory: OSError on read

    assert (await boot_prompt(store, "")).startswith(DEFAULT_SYSTEM_PROMPT)


@pytest.mark.timeout(10)
def test_read_owner_file_never_waits_on_a_pipe(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "Soul.md")
    assert read_owner_file(tmp_path / "Soul.md") == ""


def test_read_owner_file_does_not_follow_a_symlink(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("hunter2")
    soul = tmp_path / "Soul.md"
    soul.symlink_to(secret)
    assert read_owner_file(soul) == ""
