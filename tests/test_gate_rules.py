"""The core gate rules: what runs outright and what only the owner may approve."""

from pathlib import Path

import pytest

from chief.boot.walls import core_rules, prepare_read_only
from chief.config import Config
from chief.gate_rules import ALWAYS_ASK, FLOOR, CoreRules
from chief.provider.base import ToolCall


def _call(name: str, **arguments: object) -> ToolCall:
    return ToolCall(id="1", name=name, arguments=arguments)


def _rules(tmp_path: Path, **overrides: object) -> CoreRules:
    instance = tmp_path / "instance"
    for name in ("classifiers", "packages", "secrets", ".git/hooks"):
        (instance / name).mkdir(parents=True, exist_ok=True)
    (instance / "config.yaml").touch()
    defaults: dict[str, object] = {
        "instance": instance,
        "floor_paths": (
            instance / "config.yaml",
            instance / "classifiers",
            instance / "packages",
        ),
        "housekeeping": (instance / "data" / "memory", instance / "skills"),
        "private": (instance / "secrets", instance / ".git"),
        "owner_handles": frozenset({"15551234567"}),
        "always_ask": frozenset({"vault_rotate"}),
    }
    return CoreRules(**{**defaults, **overrides})  # type: ignore[arg-type]


def test_shell_is_outright_only_when_offline(tmp_path: Path) -> None:
    call = _call("shell", command="curl x")
    assert _rules(tmp_path, shell_offline=True).allowed_outright(call)
    assert not _rules(tmp_path).allowed_outright(call)


def test_housekeeping_and_exa_are_outright(tmp_path: Path) -> None:
    rules = _rules(
        tmp_path,
        mcp_servers={
            "mcp_exa_web_search_exa": "exa",
            "mcp_exa_admin_x": "exa_admin",
        },
    )
    outright = ("session", "text_owner", "finish", "chat_setup")
    for name in (*outright, "mcp_exa_web_search_exa"):
        assert rules.allowed_outright(_call(name)), name
    # A server merely named like exa, and a name no server is on record for.
    for name in ("restart", "mcp_exa_admin_x", "mcp_exa_foo"):
        assert not rules.allowed_outright(_call(name)), name


def test_messages_owner_needs_every_recipient_to_be_an_owner_handle(
    tmp_path: Path,
) -> None:
    rules = _rules(tmp_path)
    owner, stranger = "+15551234567", "+15559990000"
    assert rules.messages_owner(_call("send_msg", to=[owner], cc=[owner], text="x"))
    assert not rules.messages_owner(
        _call("send_msg", to=owner, cc=[stranger], text="x")
    )
    assert not rules.messages_owner(
        _call("send_msg", to=owner, bcc=[stranger], text="x")
    )
    malformed: list[dict[str, object]] = [
        {"to": [owner, 3]},
        {"to": [owner], "cc": stranger},
        {"to": []},
    ]
    for args in malformed:
        assert not rules.messages_owner(_call("send_msg", text="x", **args))


def test_send_msg_to_owner_handle_only(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    assert rules.messages_owner(_call("send_msg", to="+15551234567", text="hi"))
    for arguments in ({"to": "+15559990000"}, {}, {"to": "web:main"}, {"to": 5}):
        assert not rules.messages_owner(_call("send_msg", **arguments)), arguments
    # Not outright in itself: the lead's message to the owner is judged.
    assert not rules.allowed_outright(_call("send_msg", to="+15551234567"))


def test_only_housekeeping_file_writes_are_outright(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    for path in ("data/memory/facts/x.md", "skills/x/SKILL.md"):
        assert rules.allowed_outright(_call("write_file", path=path)), path
    others = (
        "notes.md",
        "data/installed.yaml",
        "data/audit.jsonl",
        "data/hooks/auto-tool-approval/modes.json",
        "data/google-workspace/server/main.py",
        "data/memory/../installed.yaml",
        "secrets/k",
        ".git/hooks/post-commit",
        str(tmp_path / "out.txt"),
    )
    for path in others:
        assert not rules.allowed_outright(_call("write_file", path=path)), path
    assert not rules.allowed_outright(_call("write_file"))
    assert not CoreRules().allowed_outright(_call("write_file", path="notes.md"))


def test_private_dirs_inside_housekeeping_are_not_outright(tmp_path: Path) -> None:
    keys = tmp_path / "instance" / "skills" / "keys"
    rules = _rules(tmp_path, private=(keys,))
    assert not rules.allowed_outright(_call("write_file", path="skills/keys/k"))


def test_session_instructions_and_settings_writes_are_judged(tmp_path: Path) -> None:
    # A thread's own files are agent-writable, so the gate judges them rather
    # than letting them through as housekeeping. The memory file is the control.
    rules = _rules(tmp_path)
    instance = tmp_path / "instance"
    session = instance / "data" / "sessions" / "web%3Amain"
    for name in ("Instructions.md", "Settings.yaml"):
        for path in (str(session / name), f"data/sessions/web%3Amain/{name}"):
            assert not rules.allowed_outright(_call("write_file", path=path)), path
            edit = _call("edit_file", path=path, old="a", new="b")
            assert not rules.allowed_outright(edit), path
    control = "data/memory/Instructions.md"
    assert rules.allowed_outright(_call("write_file", path=control))


def test_safety_writes_are_floor(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    instance = tmp_path / "instance"
    (instance / "link").symlink_to(instance / "classifiers")
    paths = (
        "config.yaml",
        str(instance / "config.yaml"),
        "classifiers/new.md",
        "classifiers/tool-approval.md",
        "packages/x/manifest.yaml",
        "link/tool-approval.md",
    )
    for path in paths:
        assert rules.owner_only(_call("write_file", path=path)) == FLOOR, path
    edit = _call("edit_file", path="config.yaml", old="exclude_tools: [x]", new="")
    assert rules.owner_only(edit) == FLOOR
    assert rules.owner_only(_call("write_file", path="notes.md")) is None


def test_always_ask_is_owner_only(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    assert rules.owner_only(_call("vault_rotate")) == ALWAYS_ASK
    assert rules.owner_only(_call("vault_read")) is None


def test_non_file_tools_never_floor(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    assert rules.owner_only(_call("shell", command="cat config.yaml")) is None
    assert rules.owner_only(_call("read_file", path="config.yaml")) is None


def test_agent_writes_to_a_sessions_own_files_are_floor(tmp_path: Path) -> None:
    """A session's Settings.yaml carries its MCP opt-ins and its Instructions.md
    reaches the prompt; the agent must not grant itself either, so a write is
    owner-only and neither auto mode nor a saved rule can clear it."""
    config = Config()
    rules = core_rules(
        config,
        tmp_path,
        prepare_read_only(config, tmp_path),
        (),
        shell_offline=False,
        mcp_servers={},
    )
    for name in ("Settings.yaml", "Instructions.md", "settings.YAML"):
        relative = f"data/sessions/cli%3Aself/{name}"
        for path in (relative, str(tmp_path / relative)):
            for call in (
                _call("write_file", path=path, content="mcp: {shown: ['*']}"),
                _call("edit_file", path=path, old="a", new="b"),
            ):
                call = rules.pin(call)
                assert not rules.allowed_outright(call), (call.name, path)
                assert rules.owner_only(call) == FLOOR, (call.name, path)
    # Controls on the same rules: housekeeping is outright, another file under
    # a session is judged, not floor.
    assert rules.allowed_outright(_call("write_file", path="skills/notes/SKILL.md"))
    notes = _call("write_file", path="data/sessions/cli%3Aself/notes.md")
    assert rules.owner_only(notes) is None
    assert rules.owner_only(_call("write_file", path="config.yaml")) == FLOOR


@pytest.mark.parametrize("there", [True, False])
def test_soul_and_the_global_instructions_are_floor_in_any_case(
    tmp_path: Path, there: bool
) -> None:
    """A disk that ignores case opens any spelling of them, so each one is floored,
    whether or not the file is there."""
    config = Config()
    rules = core_rules(
        config,
        tmp_path,
        prepare_read_only(config, tmp_path),
        (),
        shell_offline=False,
        mcp_servers={},
    )
    if not there:
        for name in ("Soul.md", "Instructions.md"):
            (tmp_path / "data" / "memory" / name).unlink()
    for name in ("soul.md", "SOUL.MD", "Soul.md", "instructions.MD"):
        path = f"data/memory/{name}"
        for spelled in (path, str(tmp_path / path)):
            call = rules.pin(_call("write_file", path=spelled, content="x"))
            assert rules.owner_only(call) == FLOOR, spelled
    # Controls: another file there, and one of these names further down.
    for name in ("notes.md", "facts/soul.md"):
        call = rules.pin(_call("write_file", path=f"data/memory/{name}"))
        assert rules.owner_only(call) is None, name


def test_agent_writes_to_a_squads_instructions_are_floor(tmp_path: Path) -> None:
    """A squad's Instructions.md reaches its leader's and members' prompts, so the
    agent must not write it, by any spelling, or through a link in the shared folder."""
    config = Config()
    rules = core_rules(
        config,
        tmp_path,
        prepare_read_only(config, tmp_path),
        (),
        shell_offline=False,
        mcp_servers={},
    )
    shared = tmp_path / "data" / "squads" / "1-x"
    shared.mkdir(parents=True)
    (shared / "link.md").symlink_to(tmp_path / "squads" / "1-x" / "Instructions.md")
    for relative in (
        "squads/1-x/Instructions.md",
        "squads/1-x/instructions.MD",
        "data/squads/1-x/link.md",
    ):
        for path in (relative, str(tmp_path / relative)):
            for call in (
                _call("write_file", path=path, content="x"),
                _call("edit_file", path=path, old="a", new="b"),
            ):
                call = rules.pin(call)
                assert not rules.allowed_outright(call), (call.name, path)
                assert rules.owner_only(call) == FLOOR, (call.name, path)
    # The shared folder itself is judged, not floor: members write there freely.
    assert rules.owner_only(_call("write_file", path="data/squads/1-x/a.md")) is None


def test_a_write_into_the_sessions_own_worktree(tmp_path: Path) -> None:
    rules = _rules(tmp_path, shell_offline=True)
    own, other = (tmp_path / "instance" / "worktrees" / n for n in ("a", "b"))
    for folder in (own, other):
        folder.mkdir(parents=True)
    (own / "out").symlink_to(other)
    assert rules.writes_into(_call("write_file", path=str(own / "x/f")), own)
    assert rules.writes_into(_call("edit_file", path="worktrees/a/f"), own)
    for path in (other / "f", own / "../b/f", own / "out/f", tmp_path / "f"):
        assert not rules.writes_into(_call("write_file", path=str(path)), own), path
    call = _call("write_file", path=str(own / "f"))
    assert not rules.writes_into(_call("read_file", path=str(own / "f")), own)
    assert not _rules(tmp_path).writes_into(call, own)  # the shell is not walled
    private = _rules(tmp_path, shell_offline=True, private=(own,))
    assert not private.writes_into(call, own)
