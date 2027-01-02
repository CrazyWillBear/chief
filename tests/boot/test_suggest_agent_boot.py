"""Chief writes an agent file only on the owner's yes (``suggest_agent``).

The real daemon, gate, broker, files and database; only the model is a stand-in.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from chief import frontmatter
from tests.boot.test_suggest_change_boot import CHAT, answer, chief, model, say
from tests.fakes import text_turn, tool_turn
from tests.squads.test_squad_cards import cards
from tests.subagents.test_subagents_async import until

HELPER = Path("agents/helper.md")
NEW = {
    "name": "helper",
    "description": "Digs things up",
    "instructions": "You are HELPER-PROMPT. Dig.",
}
OLD_FILE = """---
name: helper
description: Old words
permission_groups: [readonly]
effort: high
deny_tools: [shell]
extra: kept
---
OLD-PROMPT
"""


def suggest(**arguments: Any) -> list[Any]:
    return tool_turn("suggest_agent", arguments)


def shown(card: Any) -> dict[str, Any]:
    return dict(card.shown_as.parts["args"])


def meta() -> tuple[dict[str, Any], str]:
    head, body = frontmatter.parse(HELPER.read_text())
    return head, body.strip()


def write_old() -> None:
    HELPER.parent.mkdir(exist_ok=True)
    HELPER.write_text(OLD_FILE)


def results_of(provider: Any) -> str:
    return json.dumps([m for c in provider.calls for m in c if m["role"] == "tool"])


async def test_a_yes_writes_the_agent_and_the_next_spawn_uses_it(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    spawn = tool_turn("spawn_agent", {"name": "helper", "task": "go"})
    provider = model(suggest(**NEW), text_turn("asked"), spawn)
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        [card] = cards(app)
        assert shown(card) == {
            "change": "new agent, in helper.md",
            "name": "helper",
            "description": "Digs things up",
            "instructions": NEW["instructions"],
            "permission_groups": "Same as the chat",
            "model": f"default profile ({app.manager.defaults.default})",
        }
        assert card.shown_as.parts["always"] is False  # type: ignore[attr-defined]
        assert not HELPER.exists()

        assert "approved" in await answer(app, "yes 1")
        assert meta() == (
            {"name": "helper", "description": "Digs things up"},
            NEW["instructions"],
        )
        await say(app)
        await until(
            lambda: any("HELPER-PROMPT" in str(c[0]["content"]) for c in provider.calls)
        )


async def test_a_no_writes_nothing_and_chief_is_told(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(**NEW))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        assert "denied" in await answer(app, "no 1")
        assert not HELPER.exists()


async def test_a_change_shows_old_and_new_and_keeps_the_other_fields(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    call = suggest(name="helper", instructions="NEW-PROMPT", permission_groups=["full"])
    provider = model(call)
    async with chief(tmp_path, sock_path, provider) as app:
        write_old()
        await say(app)
        [card] = cards(app)
        seen = shown(card)
        assert seen["change"] == "changes helper.md"
        assert seen["old_instructions"] == "OLD-PROMPT"
        assert seen["instructions"] == "NEW-PROMPT"
        assert seen["old_permission_groups"] == "groups: readonly; without: shell"
        assert seen["permission_groups"] == "groups: full; without: shell"
        assert seen["description"] == "Old words"
        assert "old_description" not in seen
        assert seen["effort"] == "high"
        assert "old_effort" not in seen
        assert HELPER.read_text() == OLD_FILE

        await answer(app, "yes 1")
        head, body = meta()
        assert body == "NEW-PROMPT"
        assert head == {
            **yaml.safe_load(OLD_FILE.split("---")[1]),
            "permission_groups": ["full"],
        }


COMMENTED = """---
# who this is
name: helper
description: Old words  # short
permission_groups:
  # reads only
  - readonly  # safe
model: ""  # none yet
tools: [grep]  # and search
---

OLD-PROMPT
"""


@pytest.mark.parametrize(
    ("arguments", "edits"),
    [
        (
            {"description": "New words"},
            [("Old words", '"New words"')],
        ),
        (
            {"permission_groups": ["full"]},
            [
                (
                    "permission_groups:\n  # reads only\n  - readonly",
                    '# reads only\npermission_groups: ["full"]',
                )
            ],
        ),
        (
            {"permission_groups": [], "model": ""},
            [
                (
                    "permission_groups:\n  # reads only\n  - readonly",
                    "# reads only\n",
                ),
                ('model: ""  # none yet', "  # none yet"),
            ],
        ),
        ({"instructions": "NEW-PROMPT"}, [("OLD-PROMPT", "NEW-PROMPT")]),
    ],
)
async def test_a_change_keeps_the_owners_comments(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    edits: list[tuple[str, str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(name="helper", **arguments))
    async with chief(tmp_path, sock_path, provider) as app:
        HELPER.parent.mkdir(exist_ok=True)
        HELPER.write_text(COMMENTED)
        await say(app)
        assert "approved" in await answer(app, "yes 1")

        expected = COMMENTED
        for old, new in edits:
            expected = expected.replace(old, new)
        assert HELPER.read_text() == expected


async def test_a_field_the_file_lacks_is_added_below_the_rest(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(name="helper", permission_groups=["readonly"]))
    written = "---\nname: helper  # me\ndescription: d\n# end\n---\nhi\n"
    async with chief(tmp_path, sock_path, provider) as app:
        HELPER.parent.mkdir(exist_ok=True)
        HELPER.write_text(written)
        await say(app)
        await answer(app, "yes 1")
        assert HELPER.read_text() == written.replace(
            "# end\n", '# end\npermission_groups: ["readonly"]\n'
        )


async def test_a_file_that_cannot_be_edited_in_place_is_refused_before_any_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(name="helper", description="New"), text_turn("told"))
    written = "---\n{name: helper, description: &d Old, extra: *d}\n---\nhi\n"
    async with chief(tmp_path, sock_path, provider) as app:
        HELPER.parent.mkdir(exist_ok=True)
        HELPER.write_text(written)
        await say(app)
        await until(lambda: "without rewriting" in results_of(provider))
        assert not cards(app)
        assert HELPER.read_text() == written


async def test_a_file_changed_after_the_card_is_not_overwritten(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(name="helper", instructions="NEW-PROMPT"))
    async with chief(tmp_path, sock_path, provider) as app:
        write_old()
        await say(app)
        HELPER.write_text(OLD_FILE.replace("OLD-PROMPT", "OWNER-EDIT"))
        assert "changed since the card" in await answer(app, "yes 1")
        assert meta()[1] == "OWNER-EDIT"


async def test_a_new_agent_made_meanwhile_is_not_overwritten(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(**NEW))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        write_old()
        assert "changed since the card" in await answer(app, "yes 1")
        assert HELPER.read_text() == OLD_FILE


@pytest.mark.parametrize("file", ["Helper.md", "other.md"])
async def test_a_name_differing_only_in_case_is_refused_before_any_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(**NEW), text_turn("told"))
    async with chief(tmp_path, sock_path, provider) as app:
        HELPER.parent.mkdir(exist_ok=True)
        (HELPER.parent / file).write_text(OLD_FILE.replace("helper", "Helper"))
        await say(app)
        await until(lambda: "differs only in case" in results_of(provider))
        assert not cards(app)
        assert not HELPER.exists()


async def test_windows_line_endings_are_no_change(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(
        suggest(name="helper", instructions="One.\nTwo."), text_turn("told")
    )
    async with chief(tmp_path, sock_path, provider) as app:
        HELPER.parent.mkdir(exist_ok=True)
        HELPER.write_bytes(
            b"---\r\nname: helper\r\ndescription: d\r\n---\r\nOne.\r\nTwo.\r\n"
        )
        await say(app)
        await until(lambda: "already reads like that" in results_of(provider))
        assert not cards(app)


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        ({**NEW, "name": "../evil"}, "name"),
        ({**NEW, "name": "Readme"}, "name"),
        ({**NEW, "name": "readme"}, "name"),
        ({**NEW, "permission_groups": ["nope"]}, "unknown permission group"),
        ({**NEW, "permission_groups": "full"}, "list"),
        ({**NEW, "model": "nope"}, "profile"),
        ({**NEW, "instructions": "  "}, "instructions"),
        ({**NEW, "description": "a --- b"}, "---"),
        ({"name": "helper", "instructions": "x"}, "description"),
        ({**NEW, "tools": ["shell"]}, "takes no argument"),
    ],
)
async def test_a_bad_suggestion_is_refused_before_any_card(
    tmp_path: Path,
    sock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    why: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(**arguments), text_turn("told"))
    async with chief(tmp_path, sock_path, provider) as app:
        await say(app)
        await until(lambda: why in results_of(provider))
        assert not cards(app)
        assert not HELPER.exists()


async def test_no_hook_or_saved_rule_answers_the_card(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = model(suggest(**NEW))
    async with chief(tmp_path, sock_path, provider, gate_approved=("*",)) as app:
        await say(app)
        assert len(cards(app)) == 1
        assert not HELPER.exists()


@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
async def test_the_file_tools_card_the_owner_for_an_agent_file(
    tmp_path: Path, sock_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    monkeypatch.chdir(tmp_path)
    arguments = {"path": str(HELPER), "content": "x"}
    if tool == "edit_file":
        arguments = {"path": str(HELPER), "old": "OLD", "new": "NEW"}
    provider = model(tool_turn(tool, arguments))
    async with chief(tmp_path, sock_path, provider, gate_approved=("*",)) as app:
        write_old()
        await app.store.ensure_session(CHAT, "web")
        await say(app)
        [card] = cards(app)
        assert card.shown_as.parts["always"] is False  # type: ignore[attr-defined]
        assert HELPER.read_text() == OLD_FILE


async def test_boot_walls_agent_files_from_the_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chief.boot.walls import prepare_read_only
    from chief.config import Config

    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "agents").symlink_to(elsewhere)
    notices: list[str] = []

    paths = prepare_read_only(Config(), tmp_path, notices)

    assert tmp_path / "agents" in paths
    assert not (tmp_path / "agents").is_symlink()
    assert notices and "agents" in notices[0]

    writable = tmp_path / "writable.md"
    writable.write_text(OLD_FILE)
    os.link(writable, tmp_path / "agents/helper.md")
    prepare_read_only(Config(), tmp_path)
    assert (tmp_path / "agents/helper.md").stat().st_nlink == 1


def test_a_subagent_cannot_suggest() -> None:
    from chief.subagents import SUBAGENT_NEVER

    assert "suggest_agent" in SUBAGENT_NEVER
