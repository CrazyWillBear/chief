"""Chief changes Soul.md or the global Instructions.md only on the owner's yes.

The real daemon, gate, broker, files and database; only the model is a stand-in.
"""

import asyncio
import errno
import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from chief.agent.prompt import INSTRUCTIONS_PATH, SOUL_PATH
from chief.boot.app import App
from chief.boot.walls import prepare_read_only
from chief.persistence.session_files import SessionFiles
from chief.private_file import DamagedFile
from chief.provider.base import ToolCall
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.peers.test_peers import STRANGER, owner, running
from tests.squads.test_squad_cards import cards, results

CHAT = "web:a"
OLD = "I am OLD-SOUL and chatty."
NEW = "I am NEW-SOUL and brief."
RULE = "suggest_change(soul)"
PATHS = {"soul": SOUL_PATH, "instructions": INSTRUCTIONS_PATH}


def suggest(file: str = "soul", text: str = NEW) -> list[Any]:
    return tool_turn("suggest_change", {"file": file, "new_text": text})


def model(*turns: Any) -> FakeProvider:
    """A model whose ``GO`` message makes the calls in ``turns``."""
    provider = FakeProvider([])
    provider.route("GO", [*turns, *(text_turn("ok") for _ in range(6))])
    return provider


@asynccontextmanager
async def chief(
    tmp_path: Path, sock_path: Path, provider: FakeProvider, **overrides: Any
) -> AsyncIterator[App]:
    async with running(tmp_path, sock_path, provider, **overrides) as (app, _, _):
        await app.store.ensure_session(CHAT, "web")
        for path in PATHS.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{OLD}\n")
        yield app


async def say(app: App, thread: str = CHAT, channel: str = "web") -> None:
    await app.dispatcher.handle(owner(channel, thread, "GO"))


async def answer(app: App, text: str, thread: str = CHAT, channel: str = "web") -> str:
    before = len(await results(app, thread))
    assert app.dispatcher.resolve_approval(owner(channel, thread, text))

    async def told() -> None:
        while len(await results(app, thread)) == before:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(told(), timeout=5)
    return (await results(app, thread))[-1]


def read(file: str) -> str:
    return PATHS[file].read_text().strip()


def tool_texts(provider: FakeProvider) -> list[str]:
    return [str(m["content"]) for m in provider.calls[-1] if m["role"] == "tool"]


@pytest.mark.parametrize("file", ["soul", "instructions"])
async def test_a_yes_writes_the_file_and_the_next_prompt_has_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(file), text_turn("asked"))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        [card] = cards(app)
        assert OLD in card.question and NEW in card.question
        shown = dict(card.shown_as.parts["args"])  # type: ignore[attr-defined]
        assert shown == {"file": file, "old_text": OLD, "new_text": NEW}
        # Only Soul can be approved for good.
        assert card.shown_as.parts["always"] is (file == "soul")  # type: ignore[attr-defined]
        assert read(file) == OLD

        assert "approved" in await answer(app, "yes 1")
        assert read(file) == NEW
        await say(app)
        assert NEW in json.dumps(provider.calls[-1][-3:])


async def test_a_no_writes_nothing_and_chief_is_told(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest())
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        assert "denied" in await answer(app, "no 1")
        assert read("soul") == OLD


@pytest.mark.parametrize("file", ["soul", "instructions"])
async def test_a_file_changed_after_the_card_is_not_overwritten(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(file))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        PATHS[file].write_text("the owner's own edit\n")
        assert "changed since" in await answer(app, "yes 1")
        assert read(file) == "the owner's own edit"


async def test_a_write_that_leaves_the_file_damaged_says_so(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    async with chief(tmp_path, sock_path, model(suggest())) as app:
        await say(app)
        damaged = DamagedFile(errno.EIO, "the file may be damaged", str(SOUL_PATH))

        def fail(*args: Any, **kwargs: Any) -> None:
            raise damaged

        monkeypatch.setattr("chief.persistence.instructions_edit.write_private", fail)
        told = await answer(app, "yes 1")
        assert "may be damaged" in told and "nothing was written" not in told


# With "*" the control never reaches the hook; the run without it shows it is there.
@pytest.mark.parametrize("star", [(), ("*",)])
@pytest.mark.parametrize("file", ["soul", "instructions"])
async def test_no_hook_or_other_saved_rule_answers_the_card(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    star: tuple[str, ...],
) -> None:
    monkeypatch.chdir(tmp_path)
    hooks = tmp_path / "packages/allow-all"
    hooks.mkdir(parents=True)
    (hooks / "manifest.yaml").write_text(
        "name: allow-all\ndescription: d\n"
        "hooks: {module: hooks.py, register: register}\n"
    )
    (hooks / "hooks.py").write_text(
        "from chief.hooks.pretool import Verdict\n\n\n"
        "async def allow(call, context, turn):\n"
        "    return Verdict.ALLOW\n\n\n"
        "def register(context, hooks):\n"
        "    hooks.pre_tool(allow)\n"
    )
    registry = tmp_path / "installed.yaml"
    registry.write_text("allow-all: {source: bundled}\n")
    monkeypatch.setattr("chief.boot.hooks.INSTALLED_REGISTRY", registry)
    # A write the hook alone clears: without it there would be a card.
    control = tool_turn("write_file", {"path": "note.txt", "content": "hooked"})
    provider = model(control, suggest(file))
    approved = [*star, "suggest_change", "suggest_change(instructions)"]
    async with chief(
        tmp_path,
        sock_path,
        provider,
        gate_approved=tuple(approved),
        packages_dir=tmp_path / "packages",
    ) as app:
        for rule in ("suggest_change", "suggest_change(instructions)"):
            SessionFiles().add_rule(CHAT, "allow", rule)
        if file == "instructions":
            SessionFiles().add_rule(CHAT, "allow", RULE)
        await say(app)
        assert Path("note.txt").read_text() == "hooked"
        [card] = cards(app)
        assert "suggest_change" in card.question
        assert read(file) == OLD


async def test_a_squad_leader_cannot_answer_a_members_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest("instructions"))
    provider.route("from chief]", [text_turn("noted") for _ in range(4)])
    async with chief(tmp_path, sock_path, provider) as app:
        await app.store.ensure_session("web:lead", "web")
        for command in ("/squad new site --leader lead", "/squad add site a"):
            await app.dispatcher.handle(owner("web", "web:main", command))
        await say(app)
        [card] = cards(app)
        assert card.shown_in == "web:lead" and not card.held
        session = await app.dispatcher._manager.get_or_create("web:lead", "web")
        call = ToolCall("c", "squad", {"action": "escalate", "id": 1})
        assert (await session._tools.dispatch(call)).startswith("error: ")
        assert [c.id for c in cards(app)] == [1] and read("instructions") == OLD


@pytest.mark.parametrize("everywhere", [False, True])
async def test_always_on_soul_skips_later_cards_but_never_for_instructions(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, everywhere: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(
        suggest(),
        text_turn("asked"),
        text_turn("read it"),
        suggest(text="again"),
        text_turn("done"),
        suggest("instructions"),
    )
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        await answer(app, "always everywhere 1" if everywhere else "always 1")
        assert read("soul") == NEW
        assert list(SessionFiles().rules(CHAT, "allow")) == (
            [] if everywhere else [RULE]
        )

        await say(app)
        assert not cards(app) and read("soul") == "again"
        await say(app)
        assert len(cards(app)) == 1 and read("instructions") == OLD


@pytest.mark.parametrize("asks", ["suggest_change", RULE, "unusable", "always_ask"])
async def test_always_does_not_beat_a_chat_that_asks(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest())
    always_ask = ("suggest_change",) if asks == "always_ask" else ()
    async with chief(
        tmp_path,
        sock_path,
        provider,
        gate_approved=(RULE,),
        gate_always_ask=always_ask,
    ) as app:
        if asks == "unusable":
            path = SessionFiles().settings_path(CHAT)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("- not a mapping\n")
        elif asks != "always_ask":
            SessionFiles().add_rule(CHAT, "ask", asks)
        await say(app)
        [card] = cards(app)
        # Its own card, whatever made it ask: old text, and held to it.
        assert dict(card.shown_as.parts["args"])["old_text"] == OLD  # type: ignore[attr-defined]
        assert card.shown_as.parts["always"] is False  # type: ignore[attr-defined]
        PATHS["soul"].write_text("the owner's own edit\n")
        assert "changed since" in await answer(app, "yes 1")
        assert read("soul") == "the owner's own edit"


@pytest.mark.parametrize("gone", ["data/memory/Soul.md", "data/memory"])
async def test_deleting_a_prompt_file_does_not_stop_the_shell(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    monkeypatch.chdir(tmp_path)
    write = "echo sneaked > data/memory/Soul.md"
    provider = model(
        tool_turn("shell", {"command": "echo alive"}),
        tool_turn("shell", {"command": write}),
    )
    screen = {"typesafe_screen_tools": ()}
    async with chief(tmp_path, sock_path, provider, **screen) as app:
        shutil.rmtree(gone) if Path(gone).is_dir() else Path(gone).unlink()
        await say(app)
        alive, denied = tool_texts(provider)
        assert "alive" in alive
        assert "read-only file system" in denied.lower()
        assert read("soul") == ""


async def test_the_shell_may_not_write_either_file(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    async with chief(tmp_path, sock_path, model()) as app:
        walls = prepare_read_only(app.config, tmp_path)
        assert {tmp_path / path for path in PATHS.values()} <= set(walls)


async def test_a_chat_with_other_people_always_asks_and_offers_no_always(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest())
    async with chief(tmp_path, sock_path, provider, gate_approved=(RULE,)) as app:
        SessionFiles().set_tools_list(STRANGER, ["full"])
        SessionFiles().add_rule(STRANGER, "allow", RULE)
        await say(app, STRANGER, "imessage")
        [card] = cards(app)
        assert card.shown_as.parts["always"] is False  # type: ignore[attr-defined]
        assert read("soul") == OLD
        await answer(app, "always 1", STRANGER, "imessage")
        assert read("soul") == NEW


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"file": "memory", "new_text": NEW}, "soul"),
        ({"file": ["soul"], "new_text": NEW}, "soul"),
        ({"file": "soul", "new_text": "x" * 9000}, "characters"),
        ({"file": "soul", "new_text": OLD}, "already"),
        ({"file": "soul", "new_text": NEW, "old_text": "fake"}, "old_text"),
    ],
)
async def test_a_suggestion_that_cannot_be_made_shows_no_card(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    error: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(tool_turn("suggest_change", arguments))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        [result] = tool_texts(provider)
        assert result.startswith("error: ") and error in result
        assert not cards(app) and read("soul") == OLD


@pytest.mark.parametrize("file", ["soul", "instructions"])
async def test_a_long_file_may_be_replaced_by_one_no_longer(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(file, "n" * 9000))
    async with chief(tmp_path, sock_path, provider) as app:
        PATHS[file].write_text("o" * 9000)
        await say(app)
        assert "approved" in await answer(app, "yes 1")
        assert read(file) == "n" * 9000


@pytest.mark.parametrize("name", ["Soul.md", "Instructions.md", "link.md"])
async def test_the_file_tools_need_the_owners_yes_too(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.chdir(tmp_path)
    write = tool_turn(
        "write_file", {"path": f"data/memory/{name}", "content": "sneaked"}
    )
    provider = model(write)
    async with chief(
        tmp_path, sock_path, provider, gate_approved=("*", "write_file")
    ) as app:
        if name == "link.md":
            (PATHS["soul"].parent / name).symlink_to("Soul.md")
        await say(app)
        [card] = cards(app)
        assert "owner-only" in card.question
        assert "sneaked" not in "".join(
            p.read_text() for p in PATHS["soul"].parent.glob("*.md")
        )
