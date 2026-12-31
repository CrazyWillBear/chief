"""The booted daemon holds a chat to its own folder, or cards what it writes elsewhere.

A chat with other people is held by default. With ``files: any`` it reads any file,
and each write outside its own folder waits for the owner.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from chief.boot.app import App, build_app
from chief.config.schema import ToolProfile
from chief.gate_text import WAITING
from chief.home import enter_home
from chief.permissions import Files, Permissions
from chief.persistence.session_dirs import session_dir
from chief.persistence.session_files import SETTINGS_FILE, SessionFiles
from chief.provider.base import ToolCall
from tests.boot.test_app import make_config
from tests.fakes import CapturingAdapter, FakeProvider, text_turn
from tests.squads.test_squad_tool import until

PERSON = "+15550000009"
HELD = "error: in this chat, file tools only reach"
OWN = "permissions: {files: own}\n"
ANY = "tools: {set: writer}\n"


class Box:
    """A daemon, and what its chats' file tools answer."""

    def __init__(
        self, app: App, provider: FakeProvider, home: Path, outside: Path
    ) -> None:
        self.app = app
        self.provider = provider
        self.home = home
        self.outside = outside

    async def call(
        self,
        thread: str,
        name: str,
        path: Path | str,
        *,
        subagent: str | None = None,
        **arguments: str,
    ) -> str:
        channel = "web" if thread.startswith("web:") else "imessage"
        manager = self.app.dispatcher._manager
        await manager.get_or_create(thread, channel)
        make: Any = manager._tools_factory  # its type leaves the subagent's id out
        call = ToolCall("1", name, {"path": str(path), **arguments})
        return str(await make(thread, channel, subagent).dispatch(call))

    async def write(self, thread: str, path: Path | str, **kwargs: Any) -> str:
        return await self.call(thread, "write_file", path, content="new", **kwargs)

    def settings(self, thread: str, text: str) -> None:
        path = self.home / session_dir(thread) / SETTINGS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    async def answer(self, word: str) -> tuple[str, str]:
        """Answer the one open card; the card's text, and what the chat is told."""
        [card] = self.app.cards.approvals.open_cards()
        seen = len(self.provider.calls)
        assert self.app.cards.approvals.answer(card.id, word)
        await until(lambda: len(self.provider.calls) > seen)
        return card.question, json.dumps(self.provider.calls[-1], ensure_ascii=False)

    def cards(self) -> int:
        return len(self.app.cards.approvals.open_cards())


@pytest.fixture
async def box(tmp_path: Path, sock_path: Path) -> AsyncIterator[Box]:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "old.txt").write_text("old")
    home = enter_home()
    allow = ("read_file", "write_file", "edit_file")
    group = ToolProfile(allow=allow, permissions=Permissions(files="any"))
    config = make_config(
        tmp_path,
        sock_path,
        tool_profiles={"writer": group},
        gate_approved=("*",),  # nothing broad may skip the card
    )
    provider = FakeProvider([text_turn("ok")] * 20)
    app = await build_app(config, provider=provider)
    app.dispatcher.register(CapturingAdapter("imessage"))
    app.dispatcher.register(CapturingAdapter("web"))
    try:
        # Made up front: a chat being made starts with no settings file.
        manager = app.dispatcher._manager
        await manager.create(PERSON, "imessage")
        await manager.create("web:a", "web")
        yield Box(app, provider, home, outside.resolve())
    finally:
        await app.stop()


async def test_other_people_reach_their_own_folder_until_a_group_gives_more(
    box: Box,
) -> None:
    old = box.outside / "old.txt"
    own = box.home / session_dir(PERSON) / "note.txt"
    box.settings(PERSON, "tools: {set: file-ops}\n")
    assert "wrote" in await box.write(PERSON, own)
    assert HELD in await box.call(PERSON, "read_file", old)
    assert HELD in await box.write(PERSON, old)
    # A change counts at the next call, both ways.
    box.settings(PERSON, ANY)
    assert await box.call(PERSON, "read_file", old) == "old"
    assert "wrote" in await box.write(PERSON, own)
    assert box.cards() == 0
    box.settings(PERSON, ANY + "permissions: {files: own}\n")
    assert HELD in await box.call(PERSON, "read_file", old)
    box.settings(PERSON, ANY + "permissions: {files: everything}\n")
    assert HELD in await box.call(PERSON, "read_file", old)


@pytest.mark.parametrize("subagent", [None, "run-1"])
async def test_a_write_elsewhere_waits_for_the_owner_whatever_allows_the_call(
    box: Box, subagent: str | None
) -> None:
    # Everything is approved, and this folder needs no card in the owner's chats.
    old, new = box.outside / "old.txt", box.home / "data" / "memory" / "new.md"
    new.parent.mkdir(parents=True, exist_ok=True)
    box.settings(PERSON, ANY + "allow: ['*', write_file, edit_file]\n")
    assert WAITING in await box.write(PERSON, old, subagent=subagent)
    card, _ = await box.answer("no")
    assert "changes a file outside this chat's own folder" in card
    assert str(old) in card and old.read_text() == "old"
    assert WAITING in await box.write(PERSON, new, subagent=subagent)
    card, _ = await box.answer("yes")
    assert "creates a file outside this chat's own folder" in card
    assert new.read_text() == "new"
    edited = await box.call(
        PERSON, "edit_file", old, subagent=subagent, old="old", new="x"
    )
    assert WAITING in edited


async def test_always_covers_that_folder_in_that_chat_and_no_subfolder(
    box: Box,
) -> None:
    box.settings(PERSON, ANY)
    (box.outside / "sub").mkdir()
    # Named through a link: the card and the rule have the real folder.
    (box.home / "link").symlink_to(box.outside)
    assert WAITING in await box.write(PERSON, "link/a.txt")
    card, _ = await box.answer("always")
    assert f"files right in {box.outside}, not in its subfolders" in card
    assert "always everywhere" not in card
    allowed = SessionFiles().rules(PERSON, "allow")
    assert list(allowed) == [f'change files in "{box.outside}"']
    for subagent in (None, "run-1"):
        said = await box.write(PERSON, box.outside / "b.txt", subagent=subagent)
        assert "wrote" in said
    assert WAITING in await box.write(PERSON, box.outside / "sub" / "c.txt")
    other = "+15550000010"
    await box.app.store.ensure_session(other, "imessage")
    box.settings(other, ANY)
    assert WAITING in await box.write(other, box.outside / "b.txt")


async def test_a_rule_that_asks_beats_the_folders_rule(box: Box) -> None:
    rule = f"allow: ['change files in \"{box.outside}\"']\n"
    box.settings(PERSON, ANY + rule)
    assert "wrote" in await box.write(PERSON, box.outside / "a.txt")
    box.settings(PERSON, ANY + rule + "ask: [write_file]\n")
    assert WAITING in await box.write(PERSON, box.outside / "a.txt")


async def test_a_folder_that_is_not_there_yet_is_approved_once(box: Box) -> None:
    box.settings(PERSON, ANY)
    target = box.outside / "later" / "a.txt"
    assert WAITING in await box.write(PERSON, target)
    card, _ = await box.answer("always")
    assert "saves no rule" in card
    assert target.read_text() == "new"
    assert not SessionFiles().rules(PERSON, "allow")


async def test_an_approved_write_lands_where_the_card_said_or_nowhere(
    box: Box, tmp_path: Path
) -> None:
    box.settings(PERSON, ANY)
    target = box.outside / "a.txt"
    assert WAITING in await box.write(PERSON, target)
    box.outside.rename(tmp_path / "moved")
    box.outside.symlink_to(tmp_path / "moved")
    _, told = await box.answer("yes")
    assert "cannot write" in told
    assert not (tmp_path / "moved" / "a.txt").exists()


async def test_an_open_card_writes_nothing_once_the_chat_lost_any_file(
    box: Box,
) -> None:
    box.settings(PERSON, ANY)
    assert WAITING in await box.write(PERSON, box.outside / "a.txt")
    box.settings(PERSON, "tools: {set: file-ops}\n")
    _, told = await box.answer("yes")
    assert HELD in told
    assert not (box.outside / "a.txt").exists()


async def test_the_setup_files_and_secrets_stay_closed_with_any_file(box: Box) -> None:
    box.settings(PERSON, ANY)
    setup = session_dir(PERSON) / SETTINGS_FILE
    await box.write(PERSON, setup)
    assert WAITING in await box.write(PERSON, session_dir("web:a") / SETTINGS_FILE)
    assert (box.home / setup).read_text() == ANY
    secret = box.home / "secrets" / "key"
    secret.parent.mkdir(exist_ok=True)
    secret.write_text("hush")
    assert "you may not read it" in await box.call(PERSON, "read_file", secret)


@pytest.mark.parametrize("files", ["own", "any"])
async def test_the_owners_chat_is_held_only_by_its_own_setting(
    box: Box, files: Files
) -> None:
    old = box.outside / "old.txt"
    assert await box.call("web:a", "read_file", old) == "old"
    assert "wrote" in await box.write("web:a", old)  # as ever, no card of this kind
    box.settings("web:a", f"permissions: {{files: {files}}}\n")
    said = await box.call("web:a", "read_file", old)
    assert (HELD in said) == (files == "own")
    assert "wrote" in await box.write("web:a", session_dir("web:a") / "note.txt")


async def test_a_write_the_chat_may_not_make_raises_no_card(box: Box) -> None:
    for thread, text in ((PERSON, "tools: {set: file-ops}\n"), ("web:a", OWN)):
        box.settings(thread, text + "ask: [write_file]\n")
        assert HELD in await box.write(thread, box.outside / "a.txt")
    assert box.cards() == 0


async def test_a_write_chief_cannot_make_is_an_error_not_a_lost_turn(box: Box) -> None:
    box.settings(PERSON, ANY)
    shut = box.outside / "shut"
    shut.mkdir()
    shut.chmod(0)
    try:
        for target in (
            shut / "a.txt",
            shut / "in" / "a.txt",
            box.outside / ("n" * 300),
        ):
            assert WAITING in await box.write(PERSON, target)
            _, told = await box.answer("yes")
            assert "cannot write" in told
    finally:
        shut.chmod(0o700)


async def test_other_people_never_write_where_secrets_are(box: Box) -> None:
    box.settings(PERSON, ANY)
    secrets = box.home / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "key").write_text("hush")
    blocked = Path.home() / ".ssh" / "chief-test-key"
    link = box.outside / "link"
    link.symlink_to(secrets)
    paths = (secrets / "key", secrets / "new", blocked, link / "key")
    said = {await box.write(PERSON, path) for path in paths}
    assert all("you may not write it" in text for text in said)
    edited = await box.call(PERSON, "edit_file", secrets / "key", old="hush", new="x")
    assert "you may not write it" in edited
    assert box.cards() == 0
    assert [path.name for path in secrets.iterdir()] == ["key"]
    assert "wrote" in await box.write(
        "web:a", secrets / "new"
    )  # the owner's stores one
